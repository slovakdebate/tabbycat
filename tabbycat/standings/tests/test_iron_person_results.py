"""Tests for the "Exclude iron-person rounds from wins and ballots" switch
(`standings__exclude_iron_person_results`).

Fixture (all ballots confirmed, preliminary rounds):
    R1: A (ironed) beats B 3-0     A: win, 3/3, has_ghost   B: loss, 0/3
    R2: A (ironed) loses to C 1-2  A: loss, 1/3, has_ghost  C: win, 2/3
    R3: A has a bye with an automatic duplicate (has_ghost) — byes always count

    Switch off (and for the draw): A wins 2, points 2, ballots 7
    Switch on:                     A wins 1, points 1, ballots 3 (only the bye)
    Team speaker score always counts: A 262 + 250 + 255 = 767
    Opponents are never changed.
"""

from types import SimpleNamespace

from django.test import TestCase

from breakqual.base import StandardBreakGenerator
from breakqual.models import BreakCategory
from breakqual.utils import calculate_live_thresholds
from draw.models import Debate, DebateTeam
from draw.types import DebateSide
from importer.archive import Exporter, Importer
from participants.models import Speaker, Team
from participants.prefetch import populate_win_counts
from results.models import BallotSubmission, TeamScore
from seasonbreaks.models import BreakLeague, BreakRegion, BreakSeason, BreakTournament
from seasonbreaks.services import freeze_break_tournament
from standings.speakers import SpeakerStandingsGenerator
from standings.teams import TeamStandingsGenerator, WhoBeatWhomMetricAnnotator
from tournaments.models import Round, Tournament

TEAM_METRICS = ('points', 'wins', 'num_adjs', 'speaks_sum')


class IronPersonResultsTests(TestCase):

    def setUp(self):
        self.tournament = Tournament.objects.create(slug="ironres", name="Iron Results")
        self.a, self.b, self.c = [
            Team.objects.create(tournament=self.tournament, reference=name) for name in ("A", "B", "C")
        ]
        self.speaker_a = Speaker.objects.create(team=self.a, name="A1")
        self.r1, self.r2, self.r3 = [
            Round.objects.create(tournament=self.tournament, seq=seq, abbreviation=f"R{seq}")
            for seq in (1, 2, 3)
        ]

        self.debate(self.r1, [
            (self.a, DebateSide.AFF, dict(win=True, points=1, votes_given=3, score=262, has_ghost=True)),
            (self.b, DebateSide.NEG, dict(win=False, points=0, votes_given=0, score=255, has_ghost=False)),
        ])
        self.debate(self.r2, [
            (self.a, DebateSide.AFF, dict(win=False, points=0, votes_given=1, score=250, has_ghost=True)),
            (self.c, DebateSide.NEG, dict(win=True, points=1, votes_given=2, score=252, has_ghost=False)),
        ])
        # Byes are managed by results/bye_scores.py: let it create the bye
        # ballot, then mark it as having an automatic duplicate (as a short
        # roster does in "average" mode).
        self.tournament.preferences['draw_rules__bye_team_results'] = 'points'
        self.tournament._prefs.clear()
        bye_debate = Debate.objects.create(round=self.r3)
        DebateTeam.objects.create(debate=bye_debate, team=self.a, side=DebateSide.BYE)
        updated = TeamScore.objects.filter(debate_team__debate=bye_debate, ballot_submission__confirmed=True).update(
            votes_given=3, votes_possible=3, score=255, has_ghost=True)
        assert updated == 1

    def debate(self, round, entries):
        debate = Debate.objects.create(round=round)
        ballotsub = BallotSubmission.objects.create(debate=debate, confirmed=True,
            submitter_type=BallotSubmission.Submitter.TABROOM)
        for team, side, fields in entries:
            dt = DebateTeam.objects.create(debate=debate, team=team, side=side)
            TeamScore.objects.create(ballot_submission=ballotsub, debate_team=dt, votes_possible=3,
                                     margin=0, **fields)

    def set_switch(self, value):
        self.tournament.preferences['standings__exclude_iron_person_results'] = value
        self.tournament._prefs.clear()

    def team_metrics(self, for_draw=False, metrics=TEAM_METRICS, extra=()):
        generator = TeamStandingsGenerator(metrics, ('rank',), extra_metrics=extra, for_draw=for_draw)
        standings = generator.generate(self.tournament.team_set.all(), round=self.r3)
        return {info.team.reference: info.metrics for info in standings}

    def assert_full_results(self, metrics):
        self.assertEqual((metrics['A']['wins'], metrics['A']['points'], metrics['A']['num_adjs']), (2, 2, 7))

    def assert_opponents_unchanged(self, metrics):
        self.assertEqual((metrics['B']['wins'], metrics['B']['points'], metrics['B']['num_adjs']), (0, 0, 0))
        self.assertEqual((metrics['C']['wins'], metrics['C']['points'], metrics['C']['num_adjs']), (1, 1, 2))

    # --------------------------------------------------------------------------

    def test_switch_off_counts_everything(self):
        self.set_switch(False)
        metrics = self.team_metrics()
        self.assert_full_results(metrics)
        self.assertEqual(metrics['A']['speaks_sum'], 767)
        self.assert_opponents_unchanged(metrics)

    def test_switch_on_excludes_iron_rounds_but_not_byes(self):
        self.set_switch(True)
        metrics = self.team_metrics()
        # Only the bye counts towards wins, points and ballots
        self.assertEqual((metrics['A']['wins'], metrics['A']['points'], metrics['A']['num_adjs']), (1, 1, 3))
        # Team speaker score still counts in full
        self.assertEqual(metrics['A']['speaks_sum'], 767)
        self.assert_opponents_unchanged(metrics)

    def test_draw_still_counts_iron_rounds(self):
        self.set_switch(True)
        metrics = self.team_metrics(for_draw=True)
        self.assert_full_results(metrics)
        self.assert_opponents_unchanged(metrics)

    def test_ranking_follows_excluded_wins(self):
        self.set_switch(False)
        metrics = self.team_metrics(metrics=('wins',))
        self.assertEqual(metrics['A']['wins'], 2)
        self.set_switch(True)
        generator = TeamStandingsGenerator(('wins',), ('rank',))
        standings = generator.generate(self.tournament.team_set.all(), round=self.r3)
        ranks = {info.team.reference: info.get_ranking('rank') for info in standings}
        # A (1 counted win) and C (1 win) tie at the top; B is last
        self.assertEqual(ranks['A'], ranks['C'])
        self.assertGreater(ranks['B'], ranks['A'])

    def test_draw_strength_by_wins(self):
        # B's only opponent is A
        self.set_switch(False)
        self.assertEqual(self.team_metrics(metrics=('wins',), extra=('draw_strength',))['B']['draw_strength'], 2)
        self.set_switch(True)
        self.assertEqual(self.team_metrics(metrics=('wins',), extra=('draw_strength',))['B']['draw_strength'], 1)
        self.assertEqual(self.team_metrics(metrics=('wins',), extra=('draw_strength',), for_draw=True)['B']['draw_strength'], 2)

    def test_who_beat_whom(self):
        tsi_a, tsi_b = SimpleNamespace(team=self.a), SimpleNamespace(team=self.b)
        for exclude, expected in ((False, 1), (True, None)):
            with self.subTest(exclude=exclude):
                annotator = WhoBeatWhomMetricAnnotator(1, ('wins',))
                annotator.exclude_iron_person_results = exclude
                ts = annotator.get_team_scores(lambda x: 0, [tsi_a, tsi_b], tsi_a, self.r3)
                self.assertEqual(ts['points__sum'], expected)

    def test_speaker_standings_team_metrics(self):
        for value, expected in ((False, (2, 2)), (True, (1, 1))):
            with self.subTest(switch=value):
                self.set_switch(value)
                generator = SpeakerStandingsGenerator(('team_wins', 'team_points'), ('rank',))
                standings = generator.generate(Speaker.objects.filter(team=self.a), round=self.r3)
                info = next(iter(standings))
                self.assertEqual((info.metrics['team_wins'], info.metrics['team_points']), expected)

    def test_win_counts(self):
        for value, for_draw, expected in ((False, False, (2, 2)), (True, False, (1, 1)), (True, True, (2, 2))):
            with self.subTest(switch=value, for_draw=for_draw):
                self.set_switch(value)
                team = Team.objects.get(pk=self.a.pk)
                populate_win_counts([team], for_draw=for_draw)
                self.assertEqual((team.wins_count, team.points_count), expected)
        # Lazy properties follow the standings (switch on)
        self.set_switch(True)
        team = Team.objects.get(pk=self.a.pk)
        self.assertEqual((team.wins_count, team.points_count), (1, 1))

    def test_break_generator_uses_excluded_results(self):
        self.set_switch(True)
        self.tournament.preferences['standings__team_standings_precedence'] = ['wins', 'num_adjs']
        self.tournament._prefs.clear()
        category = BreakCategory.objects.create(tournament=self.tournament, name="Open", slug="open",
            seq=1, break_size=2, is_general=True, priority=1)
        generator = StandardBreakGenerator(category)
        generator.set_team_queryset()
        generator.retrieve_standings()
        metrics = {info.team.reference: info.metrics for info in generator.standings}
        self.assertEqual((metrics['A']['wins'], metrics['A']['num_adjs']), (1, 3))

    def test_live_thresholds_run_with_switch(self):
        category = BreakCategory.objects.create(tournament=self.tournament, name="Novice", slug="novice",
            seq=2, break_size=2, is_general=False, priority=0)
        category.team_set.add(self.a, self.b, self.c)
        round4 = Round.objects.create(tournament=self.tournament, seq=4, abbreviation="R4")
        for value in (False, True):
            with self.subTest(switch=value):
                self.set_switch(value)
                calculate_live_thresholds(category, self.tournament, round4)

    def test_season_break_freeze(self):
        league, _ = BreakLeague.objects.get_or_create(slug='sdl', defaults={'name': 'SDL'})
        season = BreakSeason.objects.create(name='Season', slug='season', league=league)
        region = BreakRegion.objects.create(name='West', season=season)
        break_tournament = BreakTournament.objects.create(season=season, region=region, tournament=self.tournament)
        for value, expected in ((False, (2, 7)), (True, (1, 3))):
            with self.subTest(switch=value):
                self.set_switch(value)
                freeze_break_tournament(break_tournament)
                # Season results identify teams by speaker score: A 767, B 255, C 252
                results = {r.speaker_score: (r.wins, r.ballots) for r in break_tournament.team_results.all()}
                self.assertEqual(results[767], expected)
                self.assertEqual(results[255], (0, 0))
                self.assertEqual(results[252], (1, 2))

    def test_archive_round_trip(self):
        for i, value in enumerate((True, False)):
            with self.subTest(switch=value):
                self.set_switch(value)
                root = Exporter(self.tournament).create_all()
                self.assertEqual(root.get('exclude-iron-person-results'), str(value).lower())
                root.set('short', f'ironres-{i}')
                importer = Importer(root)
                importer.import_tournament()
                self.assertEqual(importer.tournament.pref('exclude_iron_person_results'), value)
