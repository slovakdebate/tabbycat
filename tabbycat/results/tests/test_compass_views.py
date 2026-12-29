from datetime import datetime, timezone

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from adjallocation.models import DebateAdjudicator
from draw.models import Debate, DebateTeam
from draw.types import DebateSide
from motions.models import Motion, RoundMotion
from options.presets import JDLFirstCategoryPreferences, JDLFormatPreferences, SDLFormatPreferences
from participants.models import Adjudicator, Institution, Speaker, Team
from results.criterion_utils import apply_preset_to_tournament
from results.models import (BallotSubmission, BallotTextFeedback, CriterionPreset, CrossExamination,
    CrossExaminationScore, ScoreCriterion, SpeakerCriterionScore, TeamScore)
from tournaments.models import Round, Tournament
from utils.misc import reverse_round, reverse_tournament
from venues.models import Venue

DRAFT_FIELDS = {'confirmed': 'on', 'discarded': 'on', 'debate_result_status': Debate.STATUS_CONFIRMED}


class CompassTestMixin:
    preset = None
    n_teams = 2
    n_speakers = 3
    panel = [DebateAdjudicator.TYPE_CHAIR]

    def setUp(self):
        self.tournament = Tournament.objects.create(slug="compass", name="Compass")
        self.preset.save(self.tournament)
        # Ballots without score criteria, unless a test case adds them
        self.tournament.scorecriterion_set.all().delete()
        self.tournament.crossexamination_set.all().delete()
        self.round = Round.objects.create(tournament=self.tournament, seq=1, name="Round 1",
            abbreviation="R1", draw_status=Round.Status.RELEASED)
        institution = Institution.objects.create(code="SDA", name="SDA")
        self.debate = Debate.objects.create(round=self.round, venue=Venue.objects.create(name="Room A", priority=1))
        for side in range(self.n_teams):
            team = Team.objects.create(tournament=self.tournament, institution=institution,
                reference=f"Team {side}", use_institution_prefix=False)
            for i in range(self.n_speakers):
                Speaker.objects.create(team=team, name=f"Speaker {side}{i}")
            DebateTeam.objects.create(debate=self.debate, team=team, side=side)
        self.adjs = []
        for i, adj_type in enumerate(self.panel):
            adj = Adjudicator.objects.create(tournament=self.tournament, institution=institution,
                name=f"Judge {i}", url_key=f"judge-{i}", base_score=5)
            DebateAdjudicator.objects.create(debate=self.debate, adjudicator=adj, type=adj_type)
            self.adjs.append(adj)

    def url(self, action='add', key='judge-0'):
        return reverse_round(f'results-compass-ballot-{action}', self.round,
            kwargs={'url_key': key, 'debate_id': self.debate.id})

    def list_debates(self, key='judge-0'):
        return self.client.get(reverse_tournament('privateurls-compass-debates', self.tournament, kwargs={'url_key': key}))

    def fill(self, form, winner=0):
        """Fills in a ballot using only what the JSON describes."""
        data = {}
        for sheet in form['sheets']:
            for team in sheet['teams']:
                speakers = []
                for row in team['rows']:
                    if row.get('speaker'):
                        choices = [key for key, _ in row['speaker']['choices'] if key]
                        # A fourth speech is the reply, given by the first speaker.
                        data[row['speaker']['name']] = choices[len(speakers) % self.n_speakers]
                        speakers.append(row)
                    for field in row['parts'] or [row['total']]:
                        low = int(float(field['min']))
                        data[field['name']] = low + 2 if team['side'] == winner else low + 1
            if sheet['winner']:
                data[sheet['winner']['name']] = winner
        return data

    def submit(self, key='judge-0', winner=0, **extra):
        form = self.client.get(self.url(key=key)).json()
        return self.client.post(self.url(key=key), {**self.fill(form, winner), **extra})


class CompassBallotTestsMixin(CompassTestMixin):

    def test_submit_list_and_view(self):
        before = self.list_debates().json()
        self.assertTrue(before['can_submit'])
        self.assertEqual(before['debates'][0]['submissions'], 0)
        self.assertFalse(before['debates'][0]['viewable'])
        self.assertEqual(self.client.get(self.url('view')).status_code, 404)

        response = self.submit(**DRAFT_FIELDS)
        self.assertEqual(response.status_code, 201, response.content)

        ballot = BallotSubmission.objects.get()
        self.assertFalse(ballot.confirmed)
        self.assertFalse(ballot.discarded)
        self.assertTrue(ballot.private_url)
        self.assertEqual(ballot.participant_submitter_id, self.adjs[0].id)
        self.debate.refresh_from_db()
        self.assertEqual(self.debate.result_status, Debate.STATUS_DRAFT)

        self.assertEqual(self.client.get(self.url()).json()['own_submissions'], 1)
        after = self.list_debates().json()['debates'][0]
        self.assertEqual(after['submissions'], 1)
        self.assertTrue(after['viewable'])

        view = self.client.get(self.url('view')).json()
        self.assertTrue(view['supported'])
        rows = view['sheets'][0]['teams'][0]['rows']
        self.assertTrue(rows[0]['speaker']['value'])
        for row in rows:
            for field in row['parts'] or [row['total']]:
                self.assertEqual(float(field['value']), int(float(field['min'])) + 2)

    def test_out_of_range_score_saves_nothing(self):
        form = self.client.get(self.url()).json()
        data = self.fill(form)
        name = form['sheets'][0]['teams'][0]['rows'][0]['total']['name']
        data[name] = 999
        response = self.client.post(self.url(), data)
        self.assertEqual(response.status_code, 422)
        self.assertIn(name, response.json()['errors'])
        self.assertFalse(BallotSubmission.objects.exists())

    def test_unreleased_draw_is_refused(self):
        self.round.draw_status = Round.Status.CONFIRMED
        self.round.save()
        self.assertEqual(self.client.get(self.url()).status_code, 409)
        self.assertEqual(self.client.post(self.url(), {}).status_code, 409)
        self.assertEqual(self.list_debates().json()['debates'], [])

    def test_wrong_key_is_refused(self):
        for response in (self.client.get(self.url(key='nope')), self.client.post(self.url(key='nope'), {}),
                self.client.get(self.url('view', key='nope')), self.list_debates(key='nope')):
            self.assertEqual(response.status_code, 404)
            self.assertIn('error', response.json())

    def test_other_debates_are_private(self):
        Adjudicator.objects.create(tournament=self.tournament, name="Outsider", url_key="outsider", base_score=5)
        self.submit()
        self.assertEqual(self.client.get(self.url('view', key='outsider')).status_code, 404)
        self.assertEqual(self.client.post(self.url('view', key='outsider'), {'text': 'x'}).status_code, 404)
        self.assertEqual(self.client.get(self.url(key='outsider')).status_code, 409)
        self.assertEqual(self.list_debates(key='outsider').json()['debates'], [])

    def test_disabled_private_ballots(self):
        self.tournament.preferences['data_entry__participant_ballots'] = 'off'
        self.assertEqual(self.client.get(self.url()).status_code, 403)
        self.assertEqual(self.client.post(self.url(), {}).status_code, 403)
        self.assertFalse(self.list_debates().json()['can_submit'])

    def test_notes_save_and_clear(self):
        self.submit()
        self.assertEqual(self.client.post(self.url('view'), {'text': 'Good clash'}).status_code, 200)
        self.assertEqual(self.client.get(self.url('view')).json()['notes'], 'Good clash')
        self.client.post(self.url('view'), {'text': ''})
        self.assertFalse(BallotTextFeedback.objects.exists())


class CompassSDLTests(CompassBallotTestsMixin, TestCase):
    preset = SDLFormatPreferences

    def test_cross_examination_is_described_and_saved(self):
        form = self.client.get(self.url()).json()
        names = [row['name'] for row in form['sheets'][0]['teams'][0]['rows']]
        self.assertEqual(len(names), 5)  # three speeches, cross-examinations, reply
        self.submit()
        scores = {ts.debate_team.side: ts.score for ts in TeamScore.objects.all()}
        self.assertEqual(scores, {0: 12 * 3 + 10 + 10, 1: 11 * 3 + 9 + 9})

    def test_wrong_winner_saves_nothing(self):
        form = self.client.get(self.url()).json()
        data = self.fill(form)
        data[form['sheets'][0]['winner']['name']] = 1
        response = self.client.post(self.url(), data)
        self.assertEqual(response.status_code, 422)
        self.assertIn('__all__', response.json()['errors'])
        self.assertFalse(BallotSubmission.objects.exists())

    def test_missing_winner_is_an_error_not_a_crash(self):
        for individual in (True, False):
            with self.subTest(individual=individual):
                self.tournament.preferences['data_entry__individual_ballots'] = individual
                form = self.client.get(self.url()).json()
                data = self.fill(form)
                name = form['sheets'][0]['winner']['name']
                del data[name]
                response = self.client.post(self.url(), data)
                self.assertEqual(response.status_code, 422)
                self.assertIn(name, response.json()['errors'])

    def test_forfeit(self):
        form = self.client.get(self.url()).json()
        teams = form['sheets'][0]['teams']
        response = self.client.post(self.url(), {
            teams[1]['forfeit']['name']: 'on', form['sheets'][0]['winner']['name']: 0,
        })
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(BallotSubmission.objects.get().forfeit)
        view = self.client.get(self.url('view')).json()
        self.assertEqual([team['forfeit']['value'] for team in view['sheets'][0]['teams']], [False, True])

    def test_unsupported_format_is_flagged(self):
        self.tournament.preferences['debate_rules__speaker_ranks'] = 'any'
        self.assertEqual(self.client.get(self.url()).json()['supported'], False)


class CompassPanelTests(CompassTestMixin, TestCase):
    preset = SDLFormatPreferences
    panel = [DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL, DebateAdjudicator.TYPE_PANEL]

    def test_each_judge_submits_and_sees_only_their_own(self):
        self.assertEqual(self.submit().status_code, 201)
        self.assertFalse(self.list_debates('judge-1').json()['debates'][0]['viewable'])
        second = self.client.get(self.url(key='judge-1')).json()
        self.assertTrue(second['prefilled'])
        self.assertEqual(second['previous_submissions'], 0)
        self.assertEqual(second['own_submissions'], 0)
        self.assertEqual(second['sheets'][0]['teams'][0]['rows'][0]['total']['value'], '')
        self.assertEqual(self.submit('judge-1', winner=1).status_code, 201)
        view = self.client.get(self.url('view', key='judge-1')).json()
        self.assertEqual(view['sheets'][0]['winner']['value'], '1')

    def test_whole_panel_on_one_ballot(self):
        self.tournament.preferences['data_entry__individual_ballots'] = False
        form = self.client.get(self.url()).json()
        self.assertEqual([s['adjudicator'] for s in form['sheets']], ["Judge 0", "Judge 1", "Judge 2"])
        self.assertIsNone(form['sheets'][1]['teams'][0]['rows'][0]['speaker'])
        self.assertEqual(self.submit().status_code, 201)


class CompassJDLSecondCategoryTests(CompassBallotTestsMixin, TestCase):
    preset = JDLFormatPreferences
    n_speakers = 2


class CompassJDLFirstCategoryTests(CompassBallotTestsMixin, TestCase):
    preset = JDLFirstCategoryPreferences
    n_teams = 1
    n_speakers = 1


class CompassCriteriaTests(CompassTestMixin, TestCase):
    """SDL with SDA's own speech, cross-examination and reply criteria."""
    preset = SDLFormatPreferences

    def setUp(self):
        super().setUp()
        apply_preset_to_tournament(CriterionPreset.objects.get(name='SDA Default Criteria'), self.tournament)

    def rows(self, form, team=0, sheet=0):
        return form['sheets'][sheet]['teams'][team]['rows']

    def names(self, model, **kwargs):
        return list(model.objects.filter(tournament=self.tournament, **kwargs).order_by('seq').values_list('name', flat=True))

    def assertCriteriaDescribed(self, form):  # noqa: N802
        speech = self.names(ScoreCriterion, speech_type='substantive')
        reply = self.names(ScoreCriterion, speech_type='reply')
        cross = self.names(CrossExamination)
        self.assertTrue(speech and reply and cross)
        for sheet in range(len(form['sheets'])):
            for team in range(2):
                rows = self.rows(form, team, sheet)
                self.assertEqual([[p['label'] for p in row['parts']] for row in rows], [speech] * 3 + [cross, reply])
                self.assertTrue(all(row['total']['readonly'] for row in rows))

    def test_criteria_are_described_saved_and_shown(self):
        form = self.client.get(self.url()).json()
        self.assertCriteriaDescribed(form)
        data = self.fill(form)
        response = self.client.post(self.url(), data)
        self.assertEqual(response.status_code, 201, response.content)

        n_speech = len(self.rows(form)[0]['parts'])
        n_reply = len(self.rows(form)[4]['parts'])
        self.assertEqual(SpeakerCriterionScore.objects.count(), 2 * (3 * n_speech + n_reply))
        self.assertEqual(CrossExaminationScore.objects.count(), 2 * len(self.rows(form)[3]['parts']))

        view = self.client.get(self.url('view')).json()
        self.assertCriteriaDescribed(view)
        scores = {ts.debate_team.side: ts.score for ts in TeamScore.objects.all()}
        for team in range(2):
            total = 0
            for row in self.rows(view, team):
                for part in row['parts']:
                    self.assertEqual(float(part['value']), data[part['name']])
                weighted = sum(float(part['value']) * float(part['weight']) for part in row['parts'])
                self.assertAlmostEqual(float(row['total']['value']), weighted)
                total += weighted
            self.assertAlmostEqual(scores[team], total)

    def test_criterion_errors_name_their_field(self):
        form = self.client.get(self.url()).json()
        for row in (0, 3, 4):  # speech, cross-examinations, reply
            name = self.rows(form)[row]['parts'][0]['name']
            for value in (999, ''):
                with self.subTest(name=name, value=value):
                    response = self.client.post(self.url(), {**self.fill(form), name: value})
                    self.assertEqual(response.status_code, 422)
                    self.assertIn(name, response.json()['errors'])
        self.assertFalse(BallotSubmission.objects.exists())

    def add_panellists(self):
        self.tournament.preferences['data_entry__individual_ballots'] = False
        for i in (1, 2):
            adj = Adjudicator.objects.create(tournament=self.tournament, name=f"Judge {i}", url_key=f"judge-{i}", base_score=5)
            DebateAdjudicator.objects.create(debate=self.debate, adjudicator=adj, type=DebateAdjudicator.TYPE_PANEL)

    def test_optional_criteria_can_be_left_blank(self):
        self.check_blank_optional_criteria(sheets=1)

    def test_optional_criteria_can_be_left_blank_on_a_panel_ballot(self):
        self.add_panellists()
        self.check_blank_optional_criteria(sheets=3)

    def check_blank_optional_criteria(self, sheets):
        ScoreCriterion.objects.filter(tournament=self.tournament, seq=1).update(required=False)
        CrossExamination.objects.filter(tournament=self.tournament, seq=1).update(required=False)
        form = self.client.get(self.url()).json()
        data = self.fill(form)
        for sheet in range(sheets):
            for team in range(2):
                for row in self.rows(form, team, sheet):
                    for part in row['parts']:
                        if part['optional']:
                            data[part['name']] = ''
        self.assertEqual(list(data.values()).count(''), sheets * 2 * (3 + 1))
        response = self.client.post(self.url(), data)
        self.assertEqual(response.status_code, 201, response.content)

    def test_whole_panel_on_one_ballot(self):
        self.add_panellists()
        form = self.client.get(self.url()).json()
        self.assertEqual(len(form['sheets']), 3)
        self.assertCriteriaDescribed(form)
        response = self.submit()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertCriteriaDescribed(self.client.get(self.url('view')).json())


class CompassJDLSecondCategoryCriteriaTests(CompassTestMixin, TestCase):
    preset = JDLFormatPreferences
    n_speakers = 2

    def test_criteria_are_saved(self):
        apply_preset_to_tournament(CriterionPreset.objects.get(name='SDA Default Criteria'), self.tournament)
        form = self.client.get(self.url()).json()
        self.assertTrue(all(row['parts'] for team in form['sheets'][0]['teams'] for row in team['rows']))
        response = self.submit()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(SpeakerCriterionScore.objects.exists())


class CompassJDLFirstCategoryCriteriaTests(CompassJDLSecondCategoryCriteriaTests):
    preset = JDLFirstCategoryPreferences
    n_teams = 1
    n_speakers = 1


class CompassDrawTests(CompassTestMixin, TestCase):
    preset = SDLFormatPreferences
    panel = [DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL, DebateAdjudicator.TYPE_TRAINEE]

    def setUp(self):
        super().setUp()
        self.client.cookies['django_language'] = 'en'
        self.tournament.preferences['public_features__public_draw'] = 'current'
        self.other = Debate.objects.create(round=self.round, venue=Venue.objects.create(name="Room 0", priority=1))
        Adjudicator.objects.create(tournament=self.tournament, name="Idle", url_key="idle", base_score=5)

    def get_draw(self, key='judge-0', seq=1):
        return self.client.get(reverse_tournament('privateurls-compass-draw', self.tournament,
            kwargs={'url_key': key, 'round_seq': seq}))

    def release(self, status):
        self.round.draw_status = status
        self.round.save()

    def test_lists_every_debate_by_room(self):
        round_ = self.get_draw().json()
        self.assertEqual(round_['sides'], ["Affirmative", "Negative"])
        self.assertEqual([d['room'] for d in round_['debates']], ["Room 0", "Room A"])
        self.assertEqual([d['mine'] for d in round_['debates']], [False, True])
        debate = round_['debates'][1]
        self.assertEqual(debate['teams'], ["Team 0", "Team 1"])
        self.assertEqual([(a['name'], a['chair'], a['trainee']) for a in debate['adjudicators']],
            [("Judge 0", True, False), ("Judge 1", False, False), ("Judge 2", False, True)])
        self.assertFalse(any(d['mine'] for d in self.get_draw('idle').json()['debates']))

    def test_byes_come_last(self):
        self.other.debateteam_set.create(team=self.debate.debateteam_set.first().team, side=DebateSide.BYE)
        debates = self.get_draw().json()['debates']
        self.assertEqual([d['bye'] for d in debates], [False, True])

    def test_missing_team_keeps_the_others_on_their_side(self):
        self.debate.debateteam_set.get(side=0).delete()
        self.assertEqual(self.get_draw().json()['debates'][1]['teams'], ["", "Team 1"])

    def test_unconfirmed_sides_are_not_named(self):
        Debate.objects.filter(pk=self.debate.pk).update(sides_confirmed=False)
        self.assertEqual(self.get_draw().json()['sides'], ["Team 1", "Team 2"])
        self.assertEqual(self.list_debates().json()['debates'][0]['sides'], ["Team 1", "Team 2"])

    def test_listed_debates_name_their_sides(self):
        debate = self.list_debates().json()['debates'][0]
        self.assertEqual(debate['sides'], self.get_draw().json()['sides'])
        self.assertEqual(debate['teams'], ["Team 0", "Team 1"])

    def test_unreleased_draw_is_hidden(self):
        self.release(Round.Status.CONFIRMED)
        for seq in (1, 99):
            self.assertEqual(self.get_draw(seq=seq).status_code, 404)
        self.assertEqual(self.list_debates().json()['rounds'], [])

    def test_earlier_rounds_stay_available(self):
        self.round.completed = True
        self.round.save()
        for seq, status in ((2, Round.Status.RELEASED), (3, Round.Status.DRAFT)):
            Round.objects.create(tournament=self.tournament, seq=seq, name=f"Round {seq}", abbreviation=f"R{seq}", draw_status=status)
        self.assertEqual([(r['seq'], r['current']) for r in self.list_debates().json()['rounds']], [(2, True), (1, False)])
        self.assertEqual(len(self.get_draw(seq=1).json()['debates']), 2)
        self.assertEqual(self.get_draw(seq=2).json()['debates'], [])

    def test_teams_only_release_hides_adjudicators(self):
        self.release(Round.Status.TEAMS_RELEASED)
        response = self.get_draw()
        self.assertNotContains(response, "Judge")
        self.assertNotContains(response, '"mine": true')
        listing = self.list_debates().json()
        self.assertFalse(listing['rounds'][0]['adjudicators_released'])
        self.assertEqual(listing['debates'], [])

    def test_private_draw_still_tells_judges_their_room(self):
        self.tournament.preferences['public_features__public_draw'] = 'off'
        self.assertEqual(self.get_draw().status_code, 403)
        listing = self.list_debates().json()
        self.assertFalse(listing['show_draw'])
        self.assertEqual(listing['rounds'][0]['seq'], 1)
        self.assertEqual(listing['debates'][0]['room'], "Room A")

    def test_codes_and_redactions_match_the_public_draw(self):
        self.tournament.preferences['ui_options__team_code_names'] = 'everywhere'
        Adjudicator.objects.filter(name="Judge 1").update(anonymous=True)
        Team.objects.filter(reference="Team 0").update(code_name="Falcons")
        response = self.get_draw()
        self.assertContains(response, "Falcons")
        self.assertNotContains(response, "Team 0")
        self.assertNotContains(response, "Judge 1")
        self.assertNotContains(response, "<em>")

    def test_wrong_key_is_refused(self):
        self.assertEqual(self.get_draw('nope').status_code, 404)


class CompassCurrentRoundTests(CompassTestMixin, TestCase):
    """What a judge needs just before a debate. The SDL preset keeps motions off the public site."""

    preset = SDLFormatPreferences
    panel = [DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL, DebateAdjudicator.TYPE_TRAINEE]

    def add_motion(self, text="This House would test", seq=1, info_slide="", round_=None):
        motion = Motion.objects.create(tournament=self.tournament, text=text, reference=text[:20], info_slide=info_slide)
        RoundMotion.objects.create(motion=motion, round=round_ or self.round, seq=seq)

    def set_round(self, **fields):
        Round.objects.filter(pk=self.round.pk).update(**fields)

    def current(self):
        return self.list_debates().json()['rounds'][0]

    def test_role_and_panel(self):
        for key, role, panel in (
            ('judge-0', 'chair', [("Judge 1", False, False), ("Judge 2", False, True)]),
            ('judge-1', 'panellist', [("Judge 0", True, False), ("Judge 2", False, True)]),
            ('judge-2', 'trainee', [("Judge 0", True, False), ("Judge 1", False, False)]),
        ):
            with self.subTest(key):
                listing = self.list_debates(key).json()
                self.assertEqual(listing['name'], key.replace('judge-', "Judge "))
                debate = listing['debates'][0]
                self.assertEqual(debate['role'], role)
                self.assertEqual([(a['name'], a['chair'], a['trainee']) for a in debate['panel']], panel)

    def test_panel_respects_redactions(self):
        Adjudicator.objects.filter(name="Judge 1").update(anonymous=True)
        response = self.list_debates()
        self.assertNotContains(response, "Judge 1")
        self.assertNotContains(response, "<em>")

    def test_motions_appear_only_while_released(self):
        self.add_motion(info_slide="Some context")
        S = Round.MotionsStatus  # noqa: N806
        for status in (S.NOT_RELEASED, S.INFO_SLIDES_RELEASED, S.MOTIONS_RELEASED, S.NOT_RELEASED):
            with self.subTest(status):
                self.set_round(motions_status=status)
                response = self.list_debates()
                if status == S.MOTIONS_RELEASED:
                    [motion] = response.json()['rounds'][0]['motions']
                    self.assertEqual(motion['text'], "This House would test")
                    self.assertEqual(motion['info_slide'], "Some context")
                else:
                    self.assertIsNone(response.json()['rounds'][0]['motions'])
                    self.assertNotContains(response, "This House")
                    self.assertNotContains(response, "context")

    def test_info_slide_is_plain_text(self):
        self.add_motion(info_slide='<p>Some <b>context</b> &amp;\nmore &lt;b&gt;</p><ul><li>one</li><li>two</li></ul><p>a<br>b</p>')
        self.set_round(motions_status=Round.MotionsStatus.MOTIONS_RELEASED)
        self.assertEqual(self.current()['motions'][0]['info_slide'], "Some context & more <b>\n\n• one\n• two\n\na\nb")

    def test_several_motions_keep_their_order(self):
        self.add_motion("Second", seq=2)
        self.add_motion("First", seq=1)
        self.set_round(motions_status=Round.MotionsStatus.MOTIONS_RELEASED)
        self.assertEqual([m['text'] for m in self.current()['motions']], ["First", "Second"])

    def test_motion_released_before_the_draw(self):
        self.add_motion()
        self.set_round(draw_status=Round.Status.CONFIRMED)
        self.assertEqual(self.list_debates().json()['rounds'], [])
        self.set_round(motions_status=Round.MotionsStatus.MOTIONS_RELEASED)
        response = self.list_debates()
        round_ = response.json()['rounds'][0]
        self.assertEqual((round_['draw_released'], round_['adjudicators_released']), (False, False))
        self.assertEqual(len(round_['motions']), 1)
        self.assertEqual(response.json()['debates'], [])
        self.assertNotContains(response, "Room A")

    def test_future_round_with_released_motion_stays_hidden(self):
        later = Round.objects.create(tournament=self.tournament, seq=2, name="Round 2", abbreviation="R2",
            motions_status=Round.MotionsStatus.MOTIONS_RELEASED)
        self.add_motion("Later", round_=later)
        self.assertNotContains(self.list_debates(), "Later")

    def test_start_is_in_local_time(self):
        self.assertIsNone(self.current()['starts_at'])
        self.set_round(starts_at=datetime(2026, 12, 22, 13, 30, tzinfo=timezone.utc))
        with self.settings(TIME_ZONE='Europe/Bratislava'):
            self.assertEqual(self.current()['starts_at'], "14:30")

    def test_more_debates_take_no_more_queries(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.list_debates().status_code, 200)
            return len(queries)

        # The feedback form has queries of its own.
        self.tournament.preferences['data_entry__participant_feedback'] = 'off'
        count()  # fill the preference cache
        before = count()
        for i in range(3):
            debate = Debate.objects.create(round=self.round, venue=Venue.objects.create(name=f"Room {i}", priority=1))
            for adj, type_ in zip(self.adjs, self.panel):
                DebateAdjudicator.objects.create(debate=debate, adjudicator=adj, type=type_)
        self.assertEqual(count(), before)
