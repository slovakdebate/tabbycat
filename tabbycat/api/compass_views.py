"""Pages for administrators in the Compass app."""

from django.db.models import Q
from django.utils.timezone import localtime
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from actionlog.models import ActionLogEntry
from adjallocation.models import DebateAdjudicator
from draw.models import Debate
from draw.types import DebateSide
from notifications.reminders import BallotReminders
from notifications.views import BallotRemindersMixin
from options.utils import use_team_code_names_data_entry
from results.compass_views import debate_info
from results.models import BallotSubmission
from users.permissions import has_permission, Permission
from utils.misc import reverse_round, reverse_tournament

from .mixins import RoundAPIMixin
from .permissions import PerTournamentPermissionRequired


class CompassBallotStatusView(RoundAPIMixin, APIView):
    """Who has submitted a round's ballots, and which of them need the tab room."""

    permission_classes = [IsAdminUser | PerTournamentPermissionRequired]
    list_permission = Permission.VIEW_BALLOTSUBMISSIONS

    @extend_schema(exclude=True)
    def get(self, request, **kwargs):
        t = self.tournament
        debates = self.round.debate_set_with_prefetches(
            filter_args=[~Q(debateteam__side=DebateSide.BYE)], speakers=False,
        ).prefetch_related(
            'ballotsubmission_set__participant_submitter', 'ballotsubmission_set__submitter', 'ballotsubmission_set__confirmer')
        self.individual = t.pref('individual_ballots')
        self.chair_only = not self.individual or (t.pref('solo_speech_format') and t.pref('teams_in_debate') == 1)
        use_codes = use_team_code_names_data_entry(t, True)
        return Response({
            'debates': [{**debate_info(debate, use_codes), **self.ballot_status(debate)} for debate in debates],
            'to_remind': self.count_to_remind(),
        })

    def count_to_remind(self):
        """How many judges CompassBallotRemindersView would list, or 0 if it isn't available."""
        user = self.request.user
        reminders = BallotReminders(self.round)
        if not reminders.enabled or not (user.is_staff or has_permission(user, Permission.SEND_EMAILS, self.tournament)):
            return 0
        return len(reminders.owed())

    def ballot_status(self, debate):
        ballots = sorted(debate.ballotsubmission_set.all(), key=lambda b: -b.version)
        # Who owes a ballot, as in BallotReminders
        owing = {
            da.adjudicator_id: da.adjudicator.name for da in debate.debateadjudicator_set.all()
            if da.type == DebateAdjudicator.TYPE_CHAIR or (da.type == DebateAdjudicator.TYPE_PANEL and not self.chair_only)
        }
        state, missing = self.get_state(debate, [b for b in ballots if not b.discarded], owing)
        return {
            'state': state,
            'expected': len(owing),
            'missing': missing,
            'url': self.get_url(debate, state, ballots),
            'ballots': [self.serialize_ballot(b) for b in ballots],
        }

    def get_state(self, debate, ballots, owing):
        """The state, and the names of the judges whose ballots are missing. `ballots` has the newest first."""
        confirmed = next((b for b in ballots if b.confirmed), None)
        if confirmed:
            since = confirmed.confirm_timestamp or confirmed.timestamp
            if not any(b.timestamp > since for b in ballots if b != confirmed):
                return 'confirmed', []

        submitted = {b.participant_submitter_id for b in ballots if b.single_adj}
        missing = [name for adj_id, name in owing.items() if adj_id not in submitted]
        if ballots and ballots[0].single_adj and not missing:
            return 'merge', []
        if confirmed or any(not b.single_adj for b in ballots):
            return 'review', []
        if debate.result_status == Debate.STATUS_POSTPONED:
            return 'postponed', missing
        return 'partial' if ballots else 'missing', missing

    def get_url(self, debate, state, ballots):
        """The page where the tab room deals with this debate."""
        if state == 'merge':
            path = reverse_tournament('results-merge-latest', self.tournament, kwargs={'debate_id': debate.id})
        elif state in ('review', 'confirmed'):
            ballot = next(b for b in ballots if not b.discarded and (b.confirmed or state == 'review'))
            path = ballot.serialize(self.tournament)['admin_link']
        else:
            path = reverse_round('results-round-list', self.round)
        return self.request.build_absolute_uri(path)

    def serialize_ballot(self, ballot):
        if ballot.submitter_type == BallotSubmission.Submitter.AUTOMATION:
            kind = 'merged'
        else:
            kind = 'judge' if ballot.single_adj else 'debate'
        submitter = ballot.participant_submitter or ballot.submitter
        return {
            'version': ballot.version,
            'kind': kind,
            'submitter': getattr(submitter, 'name', None) or getattr(submitter, 'username', ''),
            'time': localtime(ballot.timestamp).isoformat(),
            'confirmed': ballot.confirmed,
            'confirmed_by': ballot.confirmer.username if ballot.confirmed and ballot.confirmer else '',
            'discarded': ballot.discarded,
        }


class CompassBallotRemindersView(BallotRemindersMixin, RoundAPIMixin, APIView):
    """Lists the judges who owe a ballot, and on POST reminds them, just like RemindBallotsView."""

    permission_classes = [IsAdminUser | PerTournamentPermissionRequired]
    list_permission = update_permission = Permission.SEND_EMAILS
    action_log_content_object_attr = 'round'

    @extend_schema(exclude=True)
    def get(self, request, **kwargs):
        last_sent = self.get_last_sent()
        return Response({
            **{key: [{'name': adj.name, 'owed': owed} for adj, owed in judges] for key, judges in self.get_adjudicators().items()},
            'last_sent': localtime(last_sent).isoformat() if last_sent else None,
        })

    @extend_schema(exclude=True)
    def post(self, request, **kwargs):
        return Response({'count': self.remind(agent=ActionLogEntry.Agent.API)})
