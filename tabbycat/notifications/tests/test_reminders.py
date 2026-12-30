import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings, TestCase
from django.urls import reverse

from actionlog.models import ActionLogEntry
from adjallocation.models import DebateAdjudicator
from adjfeedback.models import AdjudicatorFeedback
from adjfeedback.progress import get_feedback_progress
from draw.models import Debate
from draw.types import DebateSide
from notifications.consumers import NotificationQueueConsumer
from notifications.models import ParticipantWebPushDevice
from notifications.reminders import BallotReminders, FeedbackReminders
from results.models import BallotSubmission
from tournaments.models import Round, Tournament
from users.models import UserPermission
from utils.misc import reverse_round, reverse_tournament

from .test_changes import ChangesTestMixin


class RemindersTestMixin(ChangesTestMixin):
    """Judge 0 chairs a debate in 101 with Judge 2 on the panel, and Judge 1 chairs one in 102."""

    def setUp(self):
        super().setUp()
        self.set_prefs(data_entry__participant_ballots='private-urls', data_entry__participant_feedback='private-urls',
            data_entry__individual_ballots=False, feedback__feedback_paths='minimal')
        self.round.draw_status = Round.Status.RELEASED
        self.round.motions_status = Round.MotionsStatus.MOTIONS_RELEASED
        self.round.save()
        self.assign(self.adjs[2], self.debates[0], DebateAdjudicator.TYPE_PANEL)
        self.sent = []
        patcher = patch.object(ParticipantWebPushDevice, 'send_message', autospec=True,
            side_effect=lambda device, message: self.sent.append((device.participant.name, json.loads(message))))
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_prefs(self, **prefs):
        for name, value in prefs.items():
            self.tournament.preferences[name] = value
        # The objects keep the preferences they have read.
        self.tournament = self.round.tournament = Tournament.objects.get(pk=self.tournament.pk)

    def add_device(self, adj, language='en', active=True):
        return ParticipantWebPushDevice.objects.create(participant=adj.person_ptr, tournament=self.tournament,
            language=language, active=active, registration_id=f'https://push.example/{adj.pk}/{language}',
            p256dh='key', auth='auth')

    def submit(self, debate, adj=None, **kwargs):
        return BallotSubmission.objects.create(debate=debate, participant_submitter=adj, **kwargs)

    def confirm(self, debate):
        self.submit(debate, confirmed=True)
        Debate.objects.filter(pk=debate.pk).update(result_status=Debate.STATUS_CONFIRMED)

    def give_feedback(self, source, target, debate, **kwargs):
        return AdjudicatorFeedback.objects.create(adjudicator=target, score=5, confirmed=True,
            source_adjudicator=DebateAdjudicator.objects.get(adjudicator=source, debate=debate), **kwargs)

    def messages(self, reminders):
        self.sent.clear()
        reminders.send('https://tab.example')
        return [(name, payload['message']) for name, payload in self.sent]


@override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
class BallotRemindersTests(RemindersTestMixin, TestCase):

    def owing(self):
        return sorted(adj.name for adj in self.adjs if adj.pk in BallotReminders(self.round).owed())

    def test_one_ballot_per_debate_is_owed_by_the_chair(self):
        self.assertEqual(self.owing(), ["Judge 0", "Judge 1"])
        self.submit(self.debates[0], self.adjs[2])
        self.assertEqual(self.owing(), ["Judge 1"])

    def test_individual_ballots_are_owed_by_each_voting_judge(self):
        self.set_prefs(data_entry__individual_ballots=True)
        self.debates[1].debateadjudicator_set.update(type=DebateAdjudicator.TYPE_TRAINEE)
        self.assertEqual(self.owing(), ["Judge 0", "Judge 2"])
        self.submit(self.debates[0], self.adjs[0], single_adj=True)
        self.assertEqual(self.owing(), ["Judge 2"])

    def test_individual_ballots_with_a_ballot_from_the_tab_team(self):
        self.set_prefs(data_entry__individual_ballots=True)
        self.submit(self.debates[0])
        self.assertEqual(self.owing(), ["Judge 1"])

    def test_solo_speeches_are_scored_by_the_chair(self):
        self.set_prefs(data_entry__individual_ballots=True, debate_rules__solo_speech_format=True,
            debate_rules__teams_in_debate=1)
        self.assertEqual(self.owing(), ["Judge 0", "Judge 1"])

    def test_discarded_ballot_does_not_count(self):
        self.submit(self.debates[0], self.adjs[0], discarded=True)
        self.assertEqual(self.owing(), ["Judge 0", "Judge 1"])

    def test_confirmed_or_postponed_debate(self):
        for status in (Debate.STATUS_CONFIRMED, Debate.STATUS_POSTPONED):
            with self.subTest(status):
                Debate.objects.filter(pk=self.debates[0].pk).update(result_status=status)
                self.assertEqual(self.owing(), ["Judge 1"])

    def test_bye(self):
        self.debates[0].debateteam_set.filter(side=1).delete()
        self.debates[0].debateteam_set.update(side=DebateSide.BYE)
        self.assertEqual(self.owing(), ["Judge 1"])

    def test_not_offered_when_judges_cannot_submit(self):
        self.assertTrue(BallotReminders(self.round).enabled)
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=False):
            self.assertFalse(BallotReminders(self.round).enabled)
        self.set_prefs(data_entry__participant_ballots='off')
        self.assertFalse(BallotReminders(self.round).enabled)
        self.set_prefs(data_entry__participant_ballots='private-urls')
        self.round.draw_status = Round.Status.CONFIRMED
        self.assertFalse(BallotReminders(self.round).enabled)

    def test_not_offered_before_motions_are_released(self):
        self.round.motions_status = Round.MotionsStatus.NOT_RELEASED
        for motions, vetoes, enabled in ((True, False, False), (False, True, False), (False, False, True)):
            with self.subTest(motions=motions, vetoes=vetoes):
                self.set_prefs(motions__enable_motions=motions, motions__motion_vetoes_enabled=vetoes)
                self.assertEqual(BallotReminders(self.round).enabled, enabled)

    def test_messages(self):
        self.add_device(self.adjs[0])
        self.add_device(self.adjs[1], 'sk')
        self.add_device(self.adjs[2])
        self.assertCountEqual(self.messages(BallotReminders(self.round)), [
            ("Judge 0", "Your ballot is still missing: Round 1, 101"),
            ("Judge 1", "Ešte chýba tvoj ballot: Round 1, 102"),
        ])
        payload = self.sent[0][1]
        self.assertEqual(payload['title'], "SDL")
        self.assertRegex(payload['url'], r'^https://tab\.example/changes/privateurls/judge-\d/$')

    def test_message_without_a_room_names_the_teams(self):
        self.add_device(self.adjs[0])
        Debate.objects.filter(pk=self.debates[0].pk).update(venue=None)
        self.assertEqual(self.messages(BallotReminders(self.round)),
            [("Judge 0", "Your ballot is still missing: Round 1, 00 vs 01")])
        self.set_prefs(ui_options__team_code_names='everywhere')
        self.assertEqual(self.messages(BallotReminders(self.round)),
            [("Judge 0", "Your ballot is still missing: Round 1, Code 00 vs Code 01")])

    def test_two_debates_in_one_message(self):
        self.add_device(self.adjs[0])
        self.debates[1].debateadjudicator_set.all().delete()
        self.assign(self.adjs[0], self.debates[1])
        self.assertEqual(self.messages(BallotReminders(self.round)),
            [("Judge 0", "Your ballot is still missing: Round 1, 101, 102")])
        self.round.debate_set.update(venue=self.rooms[2])
        self.assertEqual(self.messages(BallotReminders(self.round)),
            [("Judge 0", "Your ballot is still missing: Round 1, 204")])

    def test_nothing_is_sent_once_not_offered(self):
        self.add_device(self.adjs[0])
        self.set_prefs(data_entry__participant_ballots='off')
        self.assertEqual(self.messages(BallotReminders(self.round)), [])

    def test_failing_device_does_not_stop_others(self):
        self.add_device(self.adjs[0])
        self.add_device(self.adjs[1])
        with (
            patch.object(ParticipantWebPushDevice, 'send_message', side_effect=[ValueError, None]) as send,
            self.assertLogs('notifications.push', level='ERROR'),
        ):
            BallotReminders(self.round).send('https://tab.example')
        self.assertEqual(send.call_count, 2)


@override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
class FeedbackRemindersTests(RemindersTestMixin, TestCase):

    def owed(self):
        owed = FeedbackReminders(self.tournament).owed()
        return {adj.name: owed[adj.pk] for adj in self.adjs if adj.pk in owed}

    def test_owed_once_the_ballot_is_confirmed(self):
        self.assertEqual(self.owed(), {})
        self.confirm(self.debates[0])
        self.assertEqual(self.owed(), {"Judge 0": 1})
        self.set_prefs(feedback__feedback_paths='all-adjs')
        self.assertEqual(self.owed(), {"Judge 0": 1, "Judge 2": 1})

    def test_submitted_feedback_is_not_owed(self):
        self.confirm(self.debates[0])
        self.give_feedback(self.adjs[0], self.adjs[2], self.debates[0])
        self.assertEqual(self.owed(), {})

    def test_unreleased_round(self):
        self.confirm(self.debates[0])
        Round.objects.filter(pk=self.round.pk).update(draw_status=Round.Status.CONFIRMED)
        self.assertEqual(self.owed(), {})

    def test_not_offered_when_judges_cannot_submit(self):
        self.assertTrue(FeedbackReminders(self.tournament).enabled)
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=False):
            self.assertFalse(FeedbackReminders(self.tournament).enabled)
        self.set_prefs(data_entry__participant_feedback='public')
        self.assertFalse(FeedbackReminders(self.tournament).enabled)

    def test_messages(self):
        self.add_device(self.adjs[0])
        self.add_device(self.adjs[0], 'sk')
        self.confirm(self.debates[0])
        self.assertCountEqual(self.messages(FeedbackReminders(self.tournament)), [
            ("Judge 0", "You still owe feedback on 1 adjudicator"),
            ("Judge 0", "Ešte ti chýba spätná väzba na 1 rozhodcu"),
        ])
        self.assign(self.adjs[1], self.debates[0], DebateAdjudicator.TYPE_TRAINEE)
        self.assertCountEqual(self.messages(FeedbackReminders(self.tournament)), [
            ("Judge 0", "You still owe feedback on 2 adjudicators"),
            ("Judge 0", "Ešte ti chýba spätná väzba na 2 rozhodcov"),
        ])


@override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
class RemindersViewTests(RemindersTestMixin, TestCase):

    def setUp(self):
        super().setUp()
        cache.clear()
        self.client.force_login(get_user_model().objects.create(username='admin', is_superuser=True))
        self.ballots_url = reverse_round('notifications-remind-ballots', self.round)
        self.feedback_url = reverse_tournament('notifications-remind-feedback', self.tournament)
        self.results_url = reverse_round('results-round-list', self.round)
        self.progress_url = reverse_tournament('adjfeedback-progress', self.tournament)
        self.add_device(self.adjs[0])

    def post(self, url):
        """Sends the form and returns the worker's jobs."""
        with (
            patch('notifications.views.send_on_commit') as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.response = self.client.post(url)
        return [call.args for call in queue.call_args_list]

    def test_list_separates_judges_without_notifications(self):
        self.add_device(self.adjs[1], active=False)
        response = self.client.get(self.ballots_url)
        self.assertEqual([(adj.name, owed) for adj, owed in response.context['reachable']], [("Judge 0", "101")])
        self.assertEqual([(adj.name, owed) for adj, owed in response.context['unreachable']], [("Judge 1", "102")])
        self.assertContains(response, "Odoslať 1 pripomienku")

    def test_device_from_another_tournament_does_not_count(self):
        ParticipantWebPushDevice.objects.update(tournament=Tournament.objects.create(slug='other', name='Other'))
        response = self.client.get(self.ballots_url)
        self.assertEqual(response.context['reachable'], [])
        self.assertNotContains(response, "Odoslať")
        self.assertEqual(self.post(self.ballots_url), [])

    def test_sending_ballot_reminders(self):
        jobs = self.post(self.ballots_url)
        self.assertRedirects(self.response, self.results_url)
        self.assertEqual(jobs, [('notifications', {
            'type': 'remind', 'round_id': self.round.pk, 'base_url': 'http://testserver'})])
        entry = ActionLogEntry.objects.get()
        self.assertEqual((entry.type, entry.round), (ActionLogEntry.ActionType.REMIND_BALLOTS, self.round))
        self.assertEqual(self.client.get(self.ballots_url).context['last_sent'], entry.timestamp)

        NotificationQueueConsumer().remind(jobs[0][1])
        self.assertEqual([(name, payload['message']) for name, payload in self.sent],
            [("Judge 0", "Your ballot is still missing: Round 1, 101")])

    def test_sending_feedback_reminders(self):
        self.confirm(self.debates[0])
        self.assertContains(self.client.get(self.feedback_url), "Judge 0, spätná väzba na 1 rozhodcu")
        jobs = self.post(self.feedback_url)
        self.assertRedirects(self.response, self.progress_url)
        self.assertEqual(jobs, [('notifications', {
            'type': 'remind', 'tournament_id': self.tournament.pk, 'base_url': 'http://testserver'})])
        self.assertEqual(ActionLogEntry.objects.get().type, ActionLogEntry.ActionType.REMIND_FEEDBACK)

        NotificationQueueConsumer().remind(jobs[0][1])
        self.assertEqual([payload['message'] for _, payload in self.sent], ["You still owe feedback on 1 adjudicator"])

    def test_double_click_sends_once(self):
        self.assertEqual(len(self.post(self.ballots_url)), 1)
        self.assertEqual(self.post(self.ballots_url), [])
        self.assertRedirects(self.response, self.results_url)
        self.assertEqual(ActionLogEntry.objects.count(), 1)

    def test_whoever_submits_meanwhile_is_not_reminded(self):
        jobs = self.post(self.ballots_url)
        self.submit(self.debates[0], self.adjs[0])
        NotificationQueueConsumer().remind(jobs[0][1])
        self.assertEqual(self.sent, [])

    def test_buttons(self):
        self.confirm(self.debates[1])
        self.assertContains(self.client.get(self.results_url), "Pripomenúť balloty (1)")
        self.assertNotContains(self.client.get(self.progress_url), self.feedback_url)
        self.confirm(self.debates[0])
        self.assertNotContains(self.client.get(self.results_url), self.ballots_url)
        self.assertContains(self.client.get(self.progress_url), "Pripomenúť spätnú väzbu (1)")

    def test_progress_page_works_out_the_progress_once(self):
        with patch('adjfeedback.views.get_feedback_progress', wraps=get_feedback_progress) as page, \
                patch('notifications.reminders.get_feedback_progress', wraps=get_feedback_progress) as button:
            self.client.get(self.progress_url)
        self.assertEqual((page.call_count, button.call_count), (1, 0))

    def test_not_offered(self):
        self.set_prefs(data_entry__participant_ballots='off', data_entry__participant_feedback='off')
        self.assertNotContains(self.client.get(self.results_url), self.ballots_url)
        for url in (self.ballots_url, self.feedback_url):
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.post(url), [])
            self.assertEqual(self.response.status_code, 404)

    def test_permission(self):
        user = get_user_model().objects.create(username='limited')
        for permission in ('view.results', 'view.feedbackunsubmitted'):
            UserPermission.objects.create(user=user, tournament=self.tournament, permission=permission)
        self.client.force_login(user)
        self.assertNotContains(self.client.get(self.results_url), self.ballots_url)
        for url in (self.ballots_url, self.feedback_url):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.post(url), [])
            self.assertEqual(self.response.status_code, 403)
        UserPermission.objects.create(user=user, tournament=self.tournament, permission='send.emails')
        cache.clear()  # of permissions, but the session may be there too
        self.client.force_login(user)
        self.assertContains(self.client.get(self.results_url), self.ballots_url)
        self.assertEqual(self.client.get(self.ballots_url).status_code, 200)


@override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
class CompassBallotRemindersTests(RemindersTestMixin, TestCase):

    def setUp(self):
        super().setUp()
        cache.clear()
        self.admin = get_user_model().objects.create(username='admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.add_device(self.adjs[0])

    def request(self, method='get', name='reminders'):
        url = reverse(f'api-compass-ballot-{name}', kwargs={'tournament_slug': self.tournament.slug, 'round_seq': 1})
        with (
            patch('notifications.views.send_on_commit') as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = getattr(self.client, method)(url)
        self.jobs = [call.args for call in queue.call_args_list]
        return response

    def to_remind(self):
        return self.request(name='status').json()['to_remind']

    def test_list_does_not_send(self):
        self.assertEqual(self.request().json(), {
            'reachable': [{'name': "Judge 0", 'owed': "101"}],
            'unreachable': [{'name': "Judge 1", 'owed': "102"}],
            'last_sent': None,
        })
        self.assertEqual(self.jobs, [])
        self.assertEqual(self.to_remind(), 2)

    def test_send_once(self):
        self.assertEqual(self.request('post').json(), {'count': 1})
        self.assertEqual(self.jobs, [('notifications', {
            'type': 'remind', 'round_id': self.round.pk, 'base_url': 'http://testserver'})])
        entry = ActionLogEntry.objects.get()
        self.assertEqual((entry.type, entry.agent, entry.user, entry.round, entry.content_object), (
            ActionLogEntry.ActionType.REMIND_BALLOTS, ActionLogEntry.Agent.API, self.admin, self.round, self.round))
        self.assertIsNotNone(self.request().json()['last_sent'])
        self.assertEqual(self.request('post').json(), {'count': 1})  # a double click
        self.assertEqual(self.jobs, [])
        # Nor from Tabbycat's own page at the same time
        self.client.post(reverse_round('notifications-remind-ballots', self.round))
        self.assertEqual(ActionLogEntry.objects.count(), 1)

    def test_nobody_to_remind(self):
        ParticipantWebPushDevice.objects.all().delete()
        self.assertEqual(self.request('post').json(), {'count': 0})
        self.assertEqual((self.jobs, ActionLogEntry.objects.count()), ([], 0))

    def test_not_offered(self):
        self.set_prefs(data_entry__participant_ballots='off')
        self.assertEqual(self.to_remind(), 0)
        for method in ('get', 'post'):
            self.assertEqual(self.request(method).status_code, 404)
        self.assertEqual(self.jobs, [])

    def test_permission(self):
        user = get_user_model().objects.create(username='limited')
        UserPermission.objects.create(user=user, tournament=self.tournament, permission='view.ballotsubmission')
        self.client.force_login(user)
        self.assertEqual(self.to_remind(), 0)
        for method in ('get', 'post'):
            self.assertEqual(self.request(method).status_code, 403)
        self.client.logout()
        self.assertIn(self.request('post').status_code, (401, 403))
        self.assertEqual(self.jobs, [])
        UserPermission.objects.create(user=user, tournament=self.tournament, permission='send.emails')
        cache.clear()
        self.client.force_login(user)
        self.assertEqual(self.to_remind(), 2)
        self.assertEqual(self.request('post').json(), {'count': 1})
