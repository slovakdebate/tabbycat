from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings, TestCase

from participants.models import Adjudicator, Institution, Speaker, Team
from tournaments.models import Tournament
from users.permissions import Permission
from utils.misc import reverse_tournament
from utils.tests import CompletedTournamentTestMixin, ConditionalTableViewTestsMixin, TableViewTestsMixin


class PublicParticipantsViewTestCase(ConditionalTableViewTestsMixin, TestCase):

    view_toggle_preference = 'public_features__public_participants'
    view_name = 'participants-public-list'

    def expected_row_counts(self):
        return [
            self.tournament.adjudicator_set.count(),
            Speaker.objects.filter(team__tournament=self.tournament).count(),
        ]


@override_settings(STORAGES={**settings.STORAGES, 'staticfiles': {
    'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
}})
class ParticipantsBaseScoreTests(CompletedTournamentTestMixin, TableViewTestsMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.tournament.preferences['public_features__participants_base_score'] = True

    def get_adjs_table(self, view_name, user=None):
        cache.clear()  # sessions are cached too, so log in afterwards
        if user:
            self.client.force_login(user)
        response = self.client.get(self.reverse_url(view_name))
        self.assertEqual(response.status_code, 200)
        return self.get_table_data(response)[0]

    def test_admin_sees_base_scores_without_trailing_zero(self):
        whole, fractional = self.tournament.adjudicator_set.all()[:2]
        Adjudicator.objects.filter(pk=whole.pk).update(name="Whole", base_score=3.0)
        Adjudicator.objects.filter(pk=fractional.pk).update(name="Fractional", base_score=3.25)

        table = self.get_adjs_table('participants-list', get_user_model().objects.get(username='admin'))
        keys = [h['key'] for h in table['head']]
        column = keys.index('base-score')
        self.assertEqual(keys[column + 1], 'adjcore')
        scores = {row[0]['sort']: row[column] for row in table['data']}
        self.assertEqual(scores["Whole"], {'text': '3', 'sort': 3.0})
        self.assertEqual(scores["Fractional"], {'text': '3.25', 'sort': 3.25})
        self.assertEqual((table['sort_key'], table['sort_order']), ('base-score', 'desc'))
        # Ties keep the order of the rows, which must be alphabetical
        self.assertEqual([row[0]['sort'] for row in table['data']],
            list(self.tournament.adjudicator_set.order_by('name').values_list('name', flat=True)))

    def test_hidden_when_preference_off(self):
        self.tournament.preferences['public_features__participants_base_score'] = False
        table = self.get_adjs_table('participants-list', get_user_model().objects.get(username='admin'))
        self.assertNotIn('base-score', [h['key'] for h in table['head']])
        self.assertEqual((table['sort_key'], table['sort_order']), ('name', 'asc'))

    def test_hidden_without_feedback_overview_permission(self):
        user = get_user_model().objects.create_user(username='viewer', password='viewer')
        user.userpermission_set.create(tournament=self.tournament, permission=Permission.ACCESS_ASSISTANT)
        table = self.get_adjs_table('participants-assistant-list', user)
        self.assertNotIn('base-score', [h['key'] for h in table['head']])
        self.assertEqual((table['sort_key'], table['sort_order']), ('name', 'asc'))

    def test_hidden_from_public(self):
        self.tournament.preferences['public_features__public_participants'] = True
        table = self.get_adjs_table('participants-public-list')
        self.assertNotIn('base-score', [h['key'] for h in table['head']])
        self.assertEqual((table['sort_key'], table['sort_order']), ('name', 'asc'))


@override_settings(STORAGES={**settings.STORAGES, 'staticfiles': {
    'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
}})
class InstitutionAdjRuleViewTests(CompletedTournamentTestMixin, TableViewTestsMixin, TestCase):
    """Regression tests for the adjudicator requirement page, which raised a
    KeyError for institutions without teams or without (non-independent)
    adjudicators."""

    view_name = 'participants-adj-rule'

    def setUp(self):
        super().setUp()
        # In the demo data, Toronto has adjudicators but no teams, and Cornell
        # has one team and only an independent adjudicator.
        self.toronto = Institution.objects.get(code='Toronto')
        self.cornell = Institution.objects.get(code='Cornell')

    def get_registered_cells(self):
        cache.clear()  # sessions are cached too, so log in afterwards
        self.client.force_login(get_user_model().objects.get(username='admin'))
        response = self.client.get(self.reverse_url(self.view_name))
        self.assertResponseOK(response)
        table = self.get_table_data(response)[0]
        self.assertEqual(table['head'][1]['key'], 'reg')
        return {row[0]['text']: row[1]['text'] for row in table['data']}

    def test_institutions_without_teams_or_adjudicators(self):
        registered = self.get_registered_cells()
        self.assertEqual(registered['Toronto'], "0/2")
        self.assertEqual(registered['Cornell'], "1/0")

    def test_registrations_in_other_tournaments_are_not_counted(self):
        other = Tournament.objects.create(slug='other', name="Other tournament")
        Team.objects.create(tournament=other, institution=self.toronto, reference="Other")
        Adjudicator.objects.create(tournament=other, institution=self.cornell, name="Other judge")
        Adjudicator.objects.create(tournament=None, institution=self.cornell, name="Global judge")

        registered = self.get_registered_cells()
        self.assertEqual(registered['Toronto'], "0/2")
        self.assertEqual(registered['Cornell'], "1/0")


class SpeakerEligibilityUpdateTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        tournament = Tournament.objects.create(slug='eligibility')
        tournament.current_round = tournament.round_set.create(seq=1)
        tournament.save()
        other_tournament = Tournament.objects.create(slug='other-eligibility')
        team = tournament.team_set.create(reference='First team')
        other_team = other_tournament.team_set.create(reference='Second team')
        cls.speaker = team.speaker_set.create(name='Local speaker')
        cls.second_speaker = team.speaker_set.create(name='Second local speaker')
        cls.other_speaker = other_team.speaker_set.create(name='Other speaker')
        cls.category = tournament.speakercategory_set.create(name='Novice', slug='novice', seq=1)
        cls.other_category = other_tournament.speakercategory_set.create(name='Novice', slug='novice', seq=1)
        cls.url = reverse_tournament('participants-speaker-update-eligibility', tournament)
        cls.admin = get_user_model().objects.create(username='eligibility-admin', is_superuser=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def test_rejects_malformed_batch_before_saving(self):
        response = self.client.post(self.url, {
            self.speaker.pk: {'type': self.category.pk, 'checked': True},
            self.second_speaker.pk: {'type': self.category.pk},
        }, content_type='application/json')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.speaker.categories.exists())

    def test_rejects_cross_tournament_batch_before_saving(self):
        for speaker, category in ((self.other_speaker, self.category), (self.second_speaker, self.other_category)):
            with self.subTest(speaker=speaker, category=category):
                response = self.client.post(self.url, {
                    self.speaker.pk: {'type': self.category.pk, 'checked': True},
                    speaker.pk: {'type': category.pk, 'checked': True},
                }, content_type='application/json')

                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.speaker.categories.exists())
                self.assertFalse(speaker.categories.exists())

    def test_failed_log_rolls_back_membership(self):
        with (
            patch('participants.views.UpdateEligibilityEditView.log_action', side_effect=RuntimeError) as log,
            self.assertLogs('django.request', level='ERROR'),
            self.assertLogs('participants.views', level='ERROR'),
        ):
            response = self.client.post(self.url, {
                self.speaker.pk: {'type': self.category.pk, 'checked': True},
            }, content_type='application/json')

        log.assert_called_once()
        self.assertEqual(response.status_code, 500)
        self.assertFalse(self.speaker.categories.exists())

    def test_saves_and_removes_membership_within_tournament(self):
        for checked in (True, False):
            with self.subTest(checked=checked):
                response = self.client.post(self.url, {
                    self.speaker.pk: {'type': self.category.pk, 'checked': checked},
                }, content_type='application/json')

                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.speaker.categories.filter(pk=self.category.pk).exists(), checked)
