from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from adjallocation.models import DebateAdjudicator
from draw.models import Debate, DebateTeam
from draw.types import DebateSide
from options.presets import SDLFormatPreferences
from participants.models import Team
from results.models import BallotSubmission
from results.tests.test_compass_views import CompassTestMixin
from users.models import UserPermission
from users.permissions import Permission


class CompassBallotStatusTests(CompassTestMixin, TestCase):
    preset = SDLFormatPreferences
    panel = [DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL, DebateAdjudicator.TYPE_TRAINEE]

    def setUp(self):
        super().setUp()
        self.tournament.preferences['data_entry__individual_ballots'] = True
        self.admin = get_user_model().objects.create_superuser('admin', password='admin')
        self.client.force_login(self.admin)

    def get(self, seq=1):
        return self.client.get(reverse('api-compass-ballot-status', kwargs={
            'tournament_slug': self.tournament.slug, 'round_seq': seq}))

    def status(self):
        [debate] = self.get().json()['debates']
        return debate

    def state(self):
        debate = self.status()
        return debate['state'], debate['missing']

    def ballot(self, adj=None, **kwargs):
        """One judge's ballot, or the tab room's for the whole debate."""
        if adj is None:
            kwargs.setdefault('submitter_type', BallotSubmission.Submitter.TABROOM)
            kwargs.setdefault('submitter', self.admin)
        else:
            kwargs.setdefault('submitter_type', BallotSubmission.Submitter.PUBLIC)
            kwargs.setdefault('single_adj', True)
            kwargs['participant_submitter'] = self.adjs[adj]
        return BallotSubmission.objects.create(debate=self.debate, **kwargs)

    def confirm(self, **kwargs):
        self.debate.result_status = Debate.STATUS_CONFIRMED
        self.debate.save()
        return self.ballot(confirmed=True, confirm_timestamp=timezone.now(), **kwargs)

    def test_individual_ballots(self):
        self.assertEqual(self.state(), ('missing', ['Judge 0', 'Judge 1']))
        self.ballot(1, discarded=True)
        self.assertEqual(self.state(), ('missing', ['Judge 0', 'Judge 1']))
        self.ballot(1)
        self.assertEqual(self.state(), ('partial', ['Judge 0']))
        self.assertEqual(self.status()['expected'], 2)  # the trainee owes nothing
        self.ballot(0)
        self.assertEqual(self.state(), ('merge', []))
        self.assertIn(f'/debate/{self.debate.id}/merge/latest/', self.status()['url'])
        self.confirm(submitter_type=BallotSubmission.Submitter.AUTOMATION, submitter=None)
        self.assertEqual(self.state(), ('confirmed', []))
        kinds = [(b['version'], b['kind'], b['submitter'], b['confirmed'], b['discarded']) for b in self.status()['ballots']]
        self.assertEqual(kinds, [
            (4, 'merged', '', True, False), (3, 'judge', 'Judge 0', False, False),
            (2, 'judge', 'Judge 1', False, False), (1, 'judge', 'Judge 1', False, True),
        ])

    def test_correction_after_confirmation(self):
        self.ballot(0)
        self.ballot(1)
        confirmed = self.confirm(confirmer=self.admin)
        self.assertEqual(self.status()['ballots'][0]['confirmed_by'], 'admin')
        self.ballot(0)
        self.assertEqual(self.state(), ('merge', []))
        # Confirming it again settles the matter, even though a newer version exists.
        BallotSubmission.objects.filter(pk=confirmed.pk).update(confirm_timestamp=timezone.now() + timedelta(seconds=1))
        self.assertEqual(self.state(), ('confirmed', []))

    def test_tab_room_ballot_awaits_review(self):
        self.ballot(1)
        self.ballot()
        self.assertEqual(self.state(), ('review', []))

    def test_one_ballot_per_debate_is_owed_by_the_chair(self):
        self.tournament.preferences['data_entry__individual_ballots'] = False
        self.assertEqual(self.state(), ('missing', ['Judge 0']))
        self.ballot(1, single_adj=False)
        self.assertEqual(self.state(), ('review', []))
        self.assertEqual(self.status()['ballots'][0]['kind'], 'debate')

    def test_postponed(self):
        Debate.objects.update(result_status=Debate.STATUS_POSTPONED)
        self.assertEqual(self.state()[0], 'postponed')
        self.ballot(0)
        self.ballot(1)
        self.assertEqual(self.state()[0], 'merge')  # a failed merge is recorded as postponed too

    def test_debates(self):
        self.assertEqual(self.status()['room'], 'Room A')
        self.assertEqual(self.status()['teams'], ['Team 0', 'Team 1'])
        bye = Debate.objects.create(round=self.round)
        DebateTeam.objects.create(debate=bye, team=Team.objects.first(), side=DebateSide.BYE)
        self.assertEqual(self.status()['id'], self.debate.id)
        self.assertEqual(self.get(seq=9).status_code, 404)

    def test_queries_do_not_grow_with_debates(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.get().status_code, 200)
            return len(queries)
        self.ballot(0)
        self.get()
        before = count()
        for _i in range(3):
            debate = Debate.objects.create(round=self.round)
            for side, team in enumerate(Team.objects.all()):
                DebateTeam.objects.create(debate=debate, team=team, side=side)
            DebateAdjudicator.objects.create(debate=debate, adjudicator=self.adjs[0], type=DebateAdjudicator.TYPE_CHAIR)
            BallotSubmission.objects.create(debate=debate, participant_submitter=self.adjs[0], single_adj=True,
                submitter_type=BallotSubmission.Submitter.PUBLIC)
        self.assertEqual(count(), before)

    def test_needs_permission(self):
        self.client.logout()
        self.assertIn(self.get().status_code, (401, 403))
        user = get_user_model().objects.create_user('helper', password='helper')
        self.client.force_login(user)
        self.assertEqual(self.get().status_code, 403)
        helper = get_user_model().objects.create_user('helper2', password='helper2')
        UserPermission.objects.create(user=helper, tournament=self.tournament, permission=Permission.VIEW_BALLOTSUBMISSIONS)
        self.client.force_login(helper)
        self.assertEqual(self.get().status_code, 200)
