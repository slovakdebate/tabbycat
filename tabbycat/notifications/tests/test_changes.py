import json
import os
import signal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import OperationalError
from django.test import override_settings, TestCase

from adjallocation.models import DebateAdjudicator
from draw.models import Debate, DebateTeam
from notifications.changes import BATCH_SIZE, current_assignments, remember_release, tick
from notifications.models import ParticipantWebPushDevice, ReleasedAssignments
from participants.models import Adjudicator, Institution, Team
from tournaments.models import Round, Tournament
from utils.misc import reverse_round, reverse_tournament
from venues.models import Venue

COMMAND = 'notifications.management.commands.notifychanges'


class ChangesTestMixin:

    def setUp(self):
        self.tournament = Tournament.objects.create(slug='changes', name='Changes', short_name='SDL')
        self.round = Round.objects.create(tournament=self.tournament, seq=1, name='Round 1', abbreviation='R1',
            draw_status=Round.Status.CONFIRMED)
        self.institution = Institution.objects.create(code='SDA', name='SDA')
        self.rooms = [Venue.objects.create(tournament=self.tournament, name=name, priority=1) for name in ('101', '102', '204')]
        self.debates = [self.make_debate(i) for i in range(2)]
        self.adjs = [Adjudicator.objects.create(tournament=self.tournament, institution=self.institution,
            name=f'Judge {i}', url_key=f'judge-{i}') for i in range(3)]
        for debate, adj in zip(self.debates, self.adjs):
            self.assign(adj, debate)

    def make_debate(self, i):
        debate = Debate.objects.create(round=self.round, venue=self.rooms[i])
        for side in range(2):
            team = Team.objects.create(tournament=self.tournament, institution=self.institution,
                reference=f'{i}{side}', short_reference=f'{i}{side}', use_institution_prefix=False, code_name=f'Code {i}{side}')
            DebateTeam.objects.create(debate=debate, team=team, side=side)
        return debate

    def assign(self, adj, debate, role=DebateAdjudicator.TYPE_CHAIR):
        return DebateAdjudicator.objects.create(adjudicator=adj, debate=debate, type=role)

    def swap_sides(self, debate):
        first, second = debate.debateteam_set.order_by('side').values_list('team_id', flat=True)
        debate.debateteam_set.filter(side=0).update(team=second)
        debate.debateteam_set.filter(side=1).update(team=first)


class RememberReleaseTests(ChangesTestMixin, TestCase):

    def post(self, view):
        self.client.force_login(get_user_model().objects.get_or_create(username='admin', is_superuser=True)[0])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse_round(view, self.round))
        self.assertEqual(response.status_code, 302)
        self.round.refresh_from_db()

    def test_current_assignments(self):
        debate = self.debates[0]
        self.assertEqual(current_assignments(self.round)[str(self.adjs[0].pk)], [{
            'debate': debate.pk, 'venue': self.rooms[0].pk, 'role': 'C',
            'teams': sorted(debate.debateteam_set.values_list('team_id', flat=True)),
        }])

    def test_current_assignments_ignores_sides(self):
        before = current_assignments(self.round)
        self.swap_sides(self.debates[0])
        self.assertEqual(current_assignments(self.round), before)

    @override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
    def test_release_remembers_assignments(self):
        self.post('draw-release')
        released = ReleasedAssignments.objects.get()
        self.assertEqual(released.round, self.round)
        self.assertEqual(released.sent, current_assignments(self.round))
        self.assertEqual(released.base_url, 'http://testserver')

    @override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
    def test_release_again_replaces_assignments(self):
        self.post('draw-release')
        self.post('draw-unrelease')
        self.debates[0].debateadjudicator_set.all().delete()
        self.assign(self.adjs[0], self.debates[1], DebateAdjudicator.TYPE_PANEL)
        self.post('draw-release')
        self.assertEqual(ReleasedAssignments.objects.get().sent, current_assignments(self.round))
        self.assertEqual(ReleasedAssignments.objects.get().sent[str(self.adjs[0].pk)][0]['debate'], self.debates[1].pk)

    @override_settings(ENABLE_PUSH_NOTIFICATIONS=False)
    def test_release_without_push(self):
        self.post('draw-release')
        self.assertEqual(self.round.draw_status, Round.Status.RELEASED)
        self.assertFalse(ReleasedAssignments.objects.exists())


class TickTests(ChangesTestMixin, TestCase):

    def setUp(self):
        super().setUp()
        for adj in self.adjs:
            self.add_device(adj)
        self.release()
        self.pending = {}
        self.sent = []
        patcher = patch.object(ParticipantWebPushDevice, 'send_message', autospec=True,
            side_effect=lambda device, message: self.sent.append((device.participant.name, json.loads(message))))
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_device(self, adj, language='en'):
        return ParticipantWebPushDevice.objects.create(participant=adj.person_ptr, tournament=self.tournament,
            language=language, registration_id=f'https://push.example/{adj.pk}/{language}', p256dh='key', auth='auth')

    def release(self):
        self.round.draw_status = Round.Status.RELEASED
        self.round.save()
        remember_release(self.round, 'https://tab.example')

    def set_room(self, debate, room):
        Debate.objects.filter(pk=debate.pk).update(venue=room)

    def messages_at(self, now):
        """What a check at this time sends."""
        self.sent.clear()
        tick(self.pending, now)
        return [(name, payload['message']) for name, payload in self.sent]

    def test_room_change_waits_60_seconds(self):
        self.assertEqual(self.messages_at(0), [])
        self.set_room(self.debates[0], self.rooms[2])
        self.assertEqual(self.messages_at(0), [])
        self.assertEqual(self.messages_at(59), [])
        self.assertEqual(self.messages_at(60),
            [("Judge 0", "Change: You are the chair in 204, adjudicating 00 vs 01")])
        self.assertEqual(self.messages_at(120), [])
        self.assertEqual(self.messages_at(240), [])

    def test_another_edit_restarts_the_wait(self):
        self.set_room(self.debates[0], self.rooms[1])
        self.messages_at(0)
        self.set_room(self.debates[0], self.rooms[2])
        self.assertEqual(self.messages_at(40), [])
        self.assertEqual(self.messages_at(60), [])
        self.assertEqual(self.messages_at(100),
            [("Judge 0", "Change: You are the chair in 204, adjudicating 00 vs 01")])

    def test_edits_for_others_do_not_delay(self):
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        self.set_room(self.debates[1], None)
        self.assertEqual(self.messages_at(40), [])
        self.assertEqual([name for name, _ in self.messages_at(60)], ["Judge 0"])
        self.assertEqual([name for name, _ in self.messages_at(100)], ["Judge 1"])

    def test_undone_change_sends_nothing(self):
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        self.set_room(self.debates[0], self.rooms[0])
        self.assertEqual(self.messages_at(30), [])
        self.assertEqual(self.pending, {})
        self.set_room(self.debates[0], self.rooms[2])
        self.assertEqual(self.messages_at(70), [])  # counted afresh

    def test_moved_judge_gets_one_message(self):
        self.debates[0].debateadjudicator_set.all().delete()
        self.messages_at(0)
        self.assign(self.adjs[0], self.debates[1], DebateAdjudicator.TYPE_PANEL)
        self.assertEqual(self.messages_at(30), [])
        self.assertEqual(self.messages_at(60), [])
        self.assertEqual(self.messages_at(90),
            [("Judge 0", "Change: You are a panellist in 102, adjudicating 10 vs 11")])

    def test_new_judge_and_removed_judge(self):
        self.add_device(self.adjs[0], 'sk')
        self.add_device(self.adjs[2], 'sk')
        self.debates[0].debateadjudicator_set.all().delete()
        self.assign(self.adjs[2], self.debates[0])
        self.messages_at(0)
        self.assertCountEqual(self.messages_at(60), [
            ("Judge 0", "Change: You no longer have a debate in this round."),
            ("Judge 0", "Zmena: V tomto kole už nemáš debatu."),
            ("Judge 2", "Change: You are the chair in 101, adjudicating 00 vs 01"),
            ("Judge 2", "Zmena: Si chair v 101: 00 vs 01"),
        ])

    def test_no_room_yet(self):
        self.add_device(self.adjs[0], 'sk')
        self.set_room(self.debates[0], None)
        self.messages_at(0)
        self.assertCountEqual(self.messages_at(60), [
            ("Judge 0", "Change: You are the chair, room to be announced: 00 vs 01"),
            ("Judge 0", "Zmena: Si chair, miestnosť bude oznámená: 00 vs 01"),
        ])

    def test_two_debates_in_one_message(self):
        self.assign(self.adjs[0], self.debates[1], DebateAdjudicator.TYPE_TRAINEE)
        self.messages_at(0)
        self.assertEqual(self.messages_at(60), [("Judge 0",
            "Change: You are the chair in 101, adjudicating 00 vs 01\nYou are a trainee in 102, adjudicating 10 vs 11")])

    def test_other_panel_member_and_sides_send_nothing(self):
        self.debates[0].debateadjudicator_set.create(type=DebateAdjudicator.TYPE_PANEL, adjudicator=Adjudicator.objects.create(
            tournament=self.tournament, institution=self.institution, name="No device"))
        self.swap_sides(self.debates[0])
        self.messages_at(0)
        self.assertEqual(self.messages_at(60), [])

    def test_confirmed_ballot_sends_nothing_but_is_remembered(self):
        Debate.objects.filter(pk=self.debates[0].pk).update(result_status=Debate.STATUS_CONFIRMED)
        self.debates[0].debateadjudicator_set.all().delete()
        self.set_room(self.debates[1], self.rooms[2])
        self.messages_at(0)
        self.assertEqual([name for name, _ in self.messages_at(60)], ["Judge 1"])
        self.assertEqual(ReleasedAssignments.objects.get().sent, current_assignments(self.round))

    def test_change_is_sent_despite_another_confirmed_debate(self):
        self.assign(self.adjs[0], self.debates[1])
        self.release()
        Debate.objects.filter(pk=self.debates[0].pk).update(result_status=Debate.STATUS_CONFIRMED)
        self.set_room(self.debates[1], self.rooms[2])
        self.messages_at(0)
        self.assertCountEqual(self.messages_at(60), [
            ("Judge 0", "Change: You are the chair in 204, adjudicating 10 vs 11"),
            ("Judge 1", "Change: You are the chair in 204, adjudicating 10 vs 11"),
        ])

    def test_error_for_one_judge_does_not_stop_others(self):
        self.round.debate_set.update(venue=self.rooms[2])
        self.messages_at(0)
        with (
            patch('notifications.changes.assignment_message', side_effect=[ValueError, "text"]),
            self.assertLogs('notifications.changes', level='ERROR'),
        ):
            self.assertEqual([message for _, message in self.messages_at(60)], ["Change: text"])

    def test_large_batches_are_split(self):
        self.round.debate_set.update(venue=self.rooms[2])
        self.messages_at(0)
        with patch('notifications.changes.BATCH_SIZE', 1):
            first, second, third = (self.messages_at(now) for now in (60, 61, 62))
        self.assertCountEqual([name for name, _ in first + second], ["Judge 0", "Judge 1"])
        self.assertEqual((len(first), third), (1, []))

    def test_interrupted_sending_does_not_repeat(self):
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        with patch('notifications.changes.send_changes', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            tick(self.pending, 60)
        self.assertEqual(self.messages_at(70), [])
        self.assertEqual(self.messages_at(130), [])

    def test_unreleased_or_completed_round_sends_nothing(self):
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        for fields in ({'draw_status': Round.Status.CONFIRMED}, {'draw_status': Round.Status.RELEASED, 'completed': True}):
            with self.subTest(fields):
                Round.objects.filter(pk=self.round.pk).update(**fields)
                self.assertEqual(self.messages_at(60), [])
                self.assertEqual(self.pending, {})

    def test_release_again_sends_no_change(self):
        self.messages_at(0)
        Round.objects.filter(pk=self.round.pk).update(draw_status=Round.Status.CONFIRMED)
        self.set_room(self.debates[0], self.rooms[2])
        self.assertEqual(self.messages_at(10), [])
        self.release()
        self.assertEqual(self.messages_at(60), [])
        self.assertEqual(self.messages_at(120), [])

    def test_deleted_judge(self):
        self.debates[0].debateadjudicator_set.all().delete()
        self.adjs[0].delete()
        self.messages_at(0)
        self.assertEqual(self.messages_at(60), [])
        self.assertEqual(ReleasedAssignments.objects.get().sent, current_assignments(self.round))

    def test_payload(self):
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        self.messages_at(60)
        payload = self.sent[0][1]
        self.assertEqual(payload['title'], "SDL - Round 1")
        self.assertEqual(payload['url'], 'https://tab.example' + reverse_tournament(
            'privateurls-person-index', self.tournament, kwargs={'url_key': 'judge-0'}))

    def test_slovak_title_is_as_on_release(self):
        ParticipantWebPushDevice.objects.update(language='sk')
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        self.messages_at(60)
        self.assertEqual(self.sent[0][1]['title'], "SDL – Round 1")

    def test_code_names(self):
        self.tournament.preferences['ui_options__team_code_names'] = 'everywhere'
        self.set_room(self.debates[0], self.rooms[2])
        self.messages_at(0)
        self.assertEqual(self.messages_at(60),
            [("Judge 0", "Change: You are the chair in 204, adjudicating Code 00 vs Code 01")])


class FailingDeviceTests(ChangesTestMixin, TestCase):

    def test_failing_device_does_not_stop_others_or_repeat(self):
        for i in range(2):
            ParticipantWebPushDevice.objects.create(participant=self.adjs[i].person_ptr, tournament=self.tournament,
                registration_id=f'https://push.example/{i}', p256dh='key', auth='auth')
        Round.objects.filter(pk=self.round.pk).update(draw_status=Round.Status.RELEASED)
        remember_release(self.round, 'https://tab.example')
        self.round.debate_set.update(venue=self.rooms[2])
        pending = {}
        with (
            patch('push_notifications.models.WebPushDevice.send_message', side_effect=[RuntimeError, None]) as send,
            self.assertLogs('notifications.models', level='WARNING'),
        ):
            for now in (0, 60, 120, 180):
                tick(pending, now)
        self.assertEqual(send.call_count, 2)


class CommandTests(TestCase):

    def test_command_once(self):
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=True), patch(f'{COMMAND}.tick', return_value=0) as tick:
            call_command('notifychanges', '--once')
        tick.assert_called_once()

    def test_nothing_without_push(self):
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=False), patch(f'{COMMAND}.tick') as tick:
            call_command('notifychanges', '--once')
        tick.assert_not_called()

    @override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
    def test_full_batch_is_followed_without_waiting(self):
        with (
            patch(f'{COMMAND}.tick', side_effect=[BATCH_SIZE, BATCH_SIZE, 0]) as tick,
            patch(f'{COMMAND}.threading.Event') as event,
        ):
            event.return_value.is_set.side_effect = [False, False, False, True]
            call_command('notifychanges')
        self.assertEqual(tick.call_count, 3)
        event.return_value.wait.assert_called_once()

    @override_settings(ENABLE_PUSH_NOTIFICATIONS=True)
    def test_command_survives_an_error(self):
        pending = []

        def fail_then_stop(state, now):
            pending.append(state)
            if len(pending) == 1:
                raise OperationalError("database is down")
            os.kill(os.getpid(), signal.SIGTERM)
            return 0

        with (
            patch(f'{COMMAND}.tick', side_effect=fail_then_stop),
            patch(f'{COMMAND}.POLL_SECONDS', 0),
            self.assertLogs(COMMAND, level='ERROR') as logs,
        ):
            call_command('notifychanges')
        self.assertEqual(len(pending), 2)
        self.assertIs(pending[0], pending[1])
        self.assertIn("database is down", logs.output[0])
