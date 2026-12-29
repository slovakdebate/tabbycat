from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tournaments.models import Round, Tournament, TournamentIcon
from users.models import Group, Membership
from users.permissions import Permission
from utils.misc import reverse_tournament

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 20
JPEG = b'\xff\xd8\xff' + b'1' * 20
WEBP = b'RIFF\x00\x00\x00\x00WEBP' + b'2' * 20


class TournamentIconTests(TestCase):

    def setUp(self):
        self.tournament = Tournament.objects.create(slug="cup", name="Cup")
        Round.objects.create(tournament=self.tournament, seq=1, name="Round 1", abbreviation="R1")
        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="p"))
        self.edit_url = reverse_tournament('tournament-icon-edit', self.tournament)
        self.icon_url = reverse_tournament('tournament-icon', self.tournament)

    def upload(self, data, name="icon.png"):
        return self.client.post(self.edit_url, {'icon': SimpleUploadedFile(name, data)})

    def api_icon(self):
        return self.client.get(reverse('api-tournament-list')).json()[0]['icon']

    def test_upload_replace_and_remove(self):
        self.assertIsNone(self.api_icon())
        self.assertEqual(self.client.get(self.icon_url).status_code, 404)

        addresses = set()
        for data, content_type in ((PNG, 'image/png'), (JPEG, 'image/jpeg'), (WEBP, 'image/webp')):
            with self.subTest(content_type=content_type):
                self.assertRedirects(self.upload(data), self.edit_url)
                addresses.add(self.api_icon())
                response = self.client.get(self.api_icon())
                self.assertEqual(response.content, data)
                self.assertEqual(response['Content-Type'], content_type)
                self.assertIn('immutable', response['Cache-Control'])
        self.assertEqual(len(addresses), 3)
        self.assertEqual(TournamentIcon.objects.count(), 1)

        self.assertContains(self.client.get(self.edit_url), TournamentIcon.objects.get().digest)
        self.assertRedirects(self.client.post(self.edit_url, {'remove': '1'}), self.edit_url)
        self.assertIsNone(self.api_icon())

    def test_outdated_address_is_not_cached_for_good(self):
        self.upload(PNG)
        self.assertEqual(self.client.get(self.icon_url + '?v=old')['Cache-Control'], 'no-cache')

    def test_rejects_other_files(self):
        for data in (b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', b'<html>', PNG + b'0' * 512 * 1024):
            with self.subTest(data=data[:10]):
                response = self.upload(data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].errors['icon'])
        self.assertFalse(TournamentIcon.objects.exists())

    def test_needs_permission_to_edit_settings(self):
        for permission, expected in ((Permission.VIEW_SETTINGS, 403), (Permission.EDIT_SETTINGS, 302)):
            with self.subTest(permission=permission):
                user = get_user_model().objects.create_user(username=permission, password="p")
                group = Group.objects.create(name=permission, tournament=self.tournament, permissions=[permission])
                Membership.objects.create(user=user, group=group)
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.edit_url).status_code, 200)
                self.assertEqual(self.upload(PNG).status_code, expected)
                self.assertEqual(self.client.post(self.edit_url, {'remove': '1'}).status_code, expected)
        self.client.logout()
        self.assertEqual(self.upload(PNG).status_code, 302)
        self.assertFalse(TournamentIcon.objects.exists())

    def test_icon_is_public_and_api_does_not_load_images(self):
        self.upload(PNG)
        self.client.logout()
        self.assertEqual(self.client.get(self.icon_url).content, PNG)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.api_icon())
        self.assertFalse([q for q in queries.captured_queries if '"tournaments_tournamenticon"."image"' in q['sql']])
        self.assertEqual(len([q for q in queries.captured_queries if 'tournamenticon' in q['sql']]), 1)
