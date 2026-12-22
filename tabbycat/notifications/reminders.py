"""Reminds adjudicators, when the tab team asks for it, of ballots and feedback they haven't submitted."""

from django.conf import settings
from django.utils.translation import gettext as _, gettext_lazy, ngettext

from adjallocation.models import DebateAdjudicator
from adjfeedback.progress import get_feedback_progress
from draw.models import Debate
from draw.types import DebateSide
from options.utils import use_team_code_names
from results.models import BallotSubmission
from tournaments.models import Round
from utils.misc import reverse_round, reverse_tournament

from .push import send_to_adjudicators


class BaseReminders:
    title = None
    submission_preference = None

    def __init__(self, tournament):
        self.tournament = tournament

    @property
    def url(self):
        raise NotImplementedError

    @property
    def enabled(self):
        return settings.ENABLE_PUSH_NOTIFICATIONS and self.tournament.pref(self.submission_preference) == 'private-urls'

    def owed(self):
        """What each adjudicator hasn't submitted, by adjudicator ID."""
        raise NotImplementedError

    def describe(self, owed):
        """What one adjudicator owes, for the tab team's list."""
        raise NotImplementedError

    def message(self, owed):
        """What one adjudicator owes, as they are told."""
        raise NotImplementedError

    def send(self, base_url):
        if not self.enabled:
            return
        owed = self.owed()
        send_to_adjudicators(self.tournament, base_url, list(owed),
            lambda adj_id: (self.tournament.short_name, self.message(owed[adj_id])))


class BallotReminders(BaseReminders):
    title = gettext_lazy("Remind about ballots")
    submission_preference = 'participant_ballots'

    def __init__(self, round):
        super().__init__(round.tournament)
        self.round = round

    @property
    def url(self):
        return reverse_round('notifications-remind-ballots', self.round)

    @property
    def enabled(self):
        # The ballot form refuses them until then.
        needs_motions = self.tournament.pref('enable_motions') or self.tournament.pref('motion_vetoes_enabled')
        return (super().enabled and self.round.draw_status == Round.Status.RELEASED and
            (self.round.motions_released or not needs_motions))

    def owed(self):
        t = self.tournament
        debateadjs = DebateAdjudicator.objects.filter(
            debate__round=self.round, debate__result_status__in=[Debate.STATUS_NONE, Debate.STATUS_DRAFT],
        ).exclude(debate__debateteam__side=DebateSide.BYE).exclude(type=DebateAdjudicator.TYPE_TRAINEE).select_related(
            'debate__round__tournament', 'debate__venue',
        ).prefetch_related('debate__venue__venuecategory_set', 'debate__debateteam_set__team').order_by('debate_id')
        individual = t.pref('individual_ballots')
        if not individual or (t.pref('solo_speech_format') and t.pref('teams_in_debate') == 1):
            debateadjs = debateadjs.filter(type=DebateAdjudicator.TYPE_CHAIR)

        submitted = set(BallotSubmission.objects.filter(debate__round=self.round, discarded=False).values_list(
            'debate_id', 'participant_submitter_id'))
        # A ballot without a submitter is the tab team's, for the whole debate.
        done = {debate_id for debate_id, adj_id in submitted if not individual or adj_id is None}

        owed = {}
        for da in debateadjs:
            if da.debate_id not in done and (da.debate_id, da.adjudicator_id) not in submitted:
                owed.setdefault(da.adjudicator_id, []).append(da.debate)
        return owed

    def describe(self, debates):
        use_code_names = use_team_code_names(self.tournament, admin=False)
        places = [
            debate.venue.display_name if debate.venue else debate.matchup_codes if use_code_names else debate.matchup
            for debate in debates
        ]
        return ", ".join(dict.fromkeys(places))

    def message(self, debates):
        return _("Your ballot is still missing: %(round)s, %(room)s") % {
            'round': self.round.name, 'room': self.describe(debates)}


class FeedbackReminders(BaseReminders):
    title = gettext_lazy("Remind about feedback")
    submission_preference = 'participant_feedback'

    def __init__(self, tournament, progress=None):
        super().__init__(tournament)
        self.progress = progress  # from get_feedback_progress(), if already worked out

    @property
    def url(self):
        return reverse_tournament('notifications-remind-feedback', self.tournament)

    def owed(self):
        limit = self.tournament.current_round_seq_limit  # as in the feedback form
        _teams, adjudicators = self.progress or get_feedback_progress(self.tournament)
        owed = {}
        for progress in adjudicators:
            missing = sum(
                tracker.count == 0 and tracker.round.draw_status == Round.Status.RELEASED and tracker.round.seq <= limit
                for tracker in progress.expected_trackers()
            )
            if missing:
                owed[progress.adjudicator.pk] = missing
        return owed

    def describe(self, missing):
        return ngettext(
            "feedback on %(count)d adjudicator", "feedback on %(count)d adjudicators", missing,
        ) % {'count': missing}

    def message(self, missing):
        return ngettext(
            "You still owe feedback on %(count)d adjudicator",
            "You still owe feedback on %(count)d adjudicators", missing,
        ) % {'count': missing}
