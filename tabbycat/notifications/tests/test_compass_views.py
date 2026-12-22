from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.test import override_settings, TestCase
from pywebpush import WebPushException

from notifications.models import ParticipantWebPushDevice
from participants.models import Adjudicator
from tournaments.models import Round, Tournament
from utils.misc import reverse_tournament


class CompassPushTests(TestCase):

    def setUp(self):
        self.a = Tournament.objects.create(slug="a", name="A")
        self.b = Tournament.objects.create(slug="b", name="B")
        for tournament in (self.a, self.b):
            Round.objects.create(tournament=tournament, seq=1, name="Round 1", abbreviation="R1")
        for tournament, key in [(self.a, 'judge-a'), (self.a, 'other-a'), (self.b, 'judge-b')]:
            Adjudicator.objects.create(tournament=tournament, name=key, url_key=key, base_score=5)

    def url(self, tournament, key):
        return reverse_tournament('privateurls-compass-push', tournament, kwargs={'url_key': key})

    def register(self, tournament, key, **overrides):
        return self.client.post(self.url(tournament, key), {
            'endpoint': "https://push.test/1", 'p256dh': "p" * 87, 'auth': "a" * 22, 'language': 'sk', **overrides})

    def test_registers_the_judges_device(self):
        self.assertEqual(self.register(self.a, 'judge-a').status_code, 201)
        device = ParticipantWebPushDevice.objects.get()
        self.assertEqual(device.participant.url_key, 'judge-a')
        self.assertEqual(device.tournament, self.a)
        self.assertEqual(device.registration_id, "https://push.test/1")
        self.assertEqual((device.p256dh, device.auth, device.language), ("p" * 87, "a" * 22, 'sk'))

    def test_one_phone_in_two_tournaments(self):
        self.assertEqual(self.register(self.a, 'judge-a').status_code, 201)
        self.assertEqual(self.register(self.b, 'judge-b').status_code, 201)
        self.assertEqual(ParticipantWebPushDevice.objects.count(), 2)

    def test_registering_again_reactivates(self):
        self.register(self.a, 'judge-a')
        ParticipantWebPushDevice.objects.update(active=False)
        self.register(self.a, 'judge-a')
        self.assertTrue(ParticipantWebPushDevice.objects.get().active)

    def test_next_judge_on_the_same_phone_replaces_the_first(self):
        self.register(self.a, 'judge-a')
        self.register(self.a, 'other-a')
        self.assertEqual(ParticipantWebPushDevice.objects.get().participant.url_key, 'other-a')

    def test_bad_input_saves_nothing(self):
        for bad in ({'endpoint': "http://push.test/1"}, {'endpoint': ""}, {'p256dh': "x" * 89}, {'auth': ""}, {'language': "xx"}):
            with self.subTest(bad):
                self.assertEqual(self.register(self.a, 'judge-a', **bad).status_code, 400)
        self.assertEqual(self.register(self.a, 'nope').status_code, 404)
        self.assertEqual(self.register(self.b, 'judge-a').status_code, 404)
        self.assertFalse(ParticipantWebPushDevice.objects.exists())

    def test_key(self):
        push_settings = {**settings.PUSH_NOTIFICATIONS_SETTINGS, 'application_server_key': "public"}
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=True, PUSH_NOTIFICATIONS_SETTINGS=push_settings):
            self.assertEqual(self.client.get(self.url(self.a, 'judge-a')).json(), {'key': "public"})
        with override_settings(ENABLE_PUSH_NOTIFICATIONS=False, PUSH_NOTIFICATIONS_SETTINGS=push_settings):
            self.assertEqual(self.client.get(self.url(self.a, 'judge-a')).json(), {'key': None})

    def send(self, **webpush):
        with (
            patch('push_notifications.webpush.webpush', **webpush) as sender,
            patch('push_notifications.webpush.get_manager') as manager,
        ):
            manager.return_value.get_wp_claims.return_value = {}
            for device in ParticipantWebPushDevice.objects.order_by('id'):
                device.send_message("x")
        return sender

    def test_messages_wait_half_an_hour_for_the_phone(self):
        self.register(self.a, 'judge-a')
        sender = self.send(return_value=Mock(ok=True))
        self.assertEqual(sender.call_args.kwargs['ttl'], 1800)
        self.assertEqual(sender.call_args.kwargs['timeout'], 5)

    def test_one_broken_device_does_not_stop_the_others(self):
        self.register(self.a, 'judge-a')
        self.register(self.a, 'other-a', endpoint="https://push.test/2")
        for error in (requests.ConnectionError("down"), ValueError("bad key"), WebPushException("busy", response=Mock(status_code=503))):
            with self.subTest(error), self.assertLogs('notifications.models', level='WARNING'):
                sender = self.send(side_effect=[error, Mock(ok=True)])
                self.assertEqual(sender.call_count, 2)
                # The trouble may pass, so later rounds must still be tried.
                self.assertEqual(ParticipantWebPushDevice.objects.filter(active=True).count(), 2)

    def test_a_device_that_is_gone_is_dropped(self):
        self.register(self.a, 'judge-a')
        self.send(side_effect=WebPushException("gone", response=Mock(status_code=410)))
        self.assertFalse(ParticipantWebPushDevice.objects.get().active)
