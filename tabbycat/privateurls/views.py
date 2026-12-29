import logging
from typing import Any, Dict, List, TYPE_CHECKING
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils.html import escape, format_html, format_html_join
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from adjfeedback.progress import FeedbackProgressForTeam
from checkins.models import PersonIdentifier
from checkins.utils import get_unexpired_checkins
from draw.types import DebateSide
from notifications.models import BulkNotification, SentMessage
from notifications.views import RoleColumnMixin, TournamentTemplateEmailCreateView
from participants.display import name_with_online_status_text
from participants.models import Adjudicator, Person, Speaker, SpeakerCategory
from participants.tables import AdjudicatorDebateTable, TeamDebateTable
from participants.views import BaseRecordView
from results.models import BallotSubmission
from tournaments.mixins import PersonalizablePublicTournamentPageMixin, SingleObjectByRandomisedUrlMixin, TournamentMixin
from tournaments.models import Round
from tournaments.utils import get_side_name
from users.permissions import Permission
from utils.misc import reverse_round, reverse_tournament
from utils.mixins import AdministratorMixin
from utils.tables import TabbycatTableBuilder
from utils.views import PostOnlyRedirectView, VueTableTemplateView

from .utils import populate_url_keys

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http.request import HttpRequest
    from django.http.response import HttpResponseRedirect

    from tournaments.models import Tournament

logger = logging.getLogger(__name__)


class RandomisedUrlsMixin(AdministratorMixin, TournamentMixin):

    def get_context_data(self, **kwargs) -> Dict[str, Any]:
        # These are used to choose the nav display
        tournament = self.tournament
        kwargs['exists'] = tournament.participants.exclude(Q(url_key__isnull=True) | Q(url_key='')).exists()
        kwargs['blank_exists'] = tournament.participants.filter(Q(url_key__isnull=True) | Q(url_key='')).exists()
        kwargs['to_email_exists'] = self.get_participants_to_email().exists()
        return super().get_context_data(**kwargs)

    def get_participants_to_email(self, already_sent: bool = False) -> 'QuerySet[Person]':
        subquery = SentMessage.objects.filter(
            notification__event=BulkNotification.EventType.URL,
            notification__tournament=self.tournament, email=OuterRef('email'),
        )
        people = self.tournament.participants.filter(
            email__isnull=False,
        ).exclude(
            Q(url_key__isnull=True) | Q(url_key='') | Q(email=""),
        ).annotate(
            already_sent=Exists(subquery),
        ).filter(already_sent=already_sent)
        return people


class RandomisedUrlsView(RandomisedUrlsMixin, VueTableTemplateView):

    view_permission = Permission.VIEW_PRIVATE_URLS
    template_name = 'private_urls.html'
    tables_orientation = 'columns'

    def add_url_columns(self, table: TabbycatTableBuilder, people: 'QuerySet[Person]', request: 'HttpRequest') -> TabbycatTableBuilder:
        def build_url(person):
            if not person.url_key:
                return {'text': _("no URL"), 'class': 'text-warning'}
            path = reverse_tournament('privateurls-person-index', self.tournament,
                kwargs={'url_key': person.url_key})
            return {'text': escape(request.build_absolute_uri(path)), 'class': 'small mixed-text'}

        def build_link(person):
            if not person.url_key:
                return ''
            path = reverse_tournament('privateurls-person-index', self.tournament,
                kwargs={'url_key': person.url_key})
            return {'text': "🔗", 'link': path}

        table.add_column(
            {'title': _("URL"), 'key': "url"},
            [build_url(person) for person in people],
        )
        table.add_column(
            {'title': "", 'key': "key"},
            [build_link(person) for person in people],
        )
        return table

    def get_speakers_table(self) -> TabbycatTableBuilder:
        speakers = Speaker.objects.select_related('team').prefetch_related('team__speaker_set').filter(team__tournament=self.tournament)
        table = TabbycatTableBuilder(view=self, title=_("Speakers"), sort_key="name")
        table.add_speaker_columns(speakers, categories=False)
        table.add_column(
            {'key': 'team', 'tooltip': _("Team"), 'icon': 'users'},
            [table._team_cell(speaker.team, show_emoji=True) for speaker in speakers],
        )
        self.add_url_columns(table, speakers, self.request)

        return table

    def get_adjudicators_table(self) -> TabbycatTableBuilder:
        tournament = self.tournament

        adjudicators = Adjudicator.objects.filter(tournament=tournament)
        table = TabbycatTableBuilder(view=self, title=_("Adjudicators"), sort_key="name")
        table.add_adjudicator_columns(adjudicators, show_institutions=False, show_metadata=False)
        self.add_url_columns(table, adjudicators, self.request)

        return table

    def get_tables(self) -> List[TabbycatTableBuilder]:
        return [self.get_adjudicators_table(), self.get_speakers_table()]


class GenerateRandomisedUrlsView(AdministratorMixin, TournamentMixin, PostOnlyRedirectView):

    tournament_redirect_pattern_name = 'privateurls-list'
    edit_permission = Permission.GENERATE_PRIVATE_URLS

    def post(self, request: 'HttpRequest', *args, **kwargs) -> 'HttpResponseRedirect':
        tournament = self.tournament

        nexisting_people = tournament.participants.exclude(Q(url_key__isnull=True) | Q(url_key='')).count()
        blank_people = tournament.participants.filter(Q(url_key__isnull=True) | Q(url_key=''))
        nblank_people = blank_people.count()

        if nblank_people == 0:
            messages.error(self.request, _("All participants already have private URLs. "
                "If you want to delete them, use the Edit Database area."))

        else:
            populate_url_keys(blank_people)

            generated_urls_message = ngettext(
                "A private URL was generated for %(nblank_people)d person.",
                "Private URLs were generated for all %(nblank_people)d people.",
                nblank_people,
            ) % {'nblank_people': nblank_people}
            non_generated_urls_message = ngettext(
                "The already-existing private URL for %(nexisting_people)d person was left intact.",
                "The already-existing private URLs for %(nexisting_people)d people were left intact.",
                nexisting_people,
            ) % {'nexisting_people': nexisting_people}

            if nexisting_people == 0:
                messages.success(self.request, generated_urls_message)
            else:
                messages.success(self.request, format_lazy(generated_urls_message, " ", non_generated_urls_message))

        return super().post(request, *args, **kwargs)


class EmailRandomisedUrlsView(RoleColumnMixin, TournamentTemplateEmailCreateView):
    page_subtitle = _("Private URLs")
    event = BulkNotification.EventType.URL
    subject_template = 'url_email_subject'
    message_template = 'url_email_message'

    tournament_redirect_pattern_name = 'privateurls-list'
    template_variables = TournamentTemplateEmailCreateView.template_variables + [
        ("URL", _("recipient private URL")),
        ("KEY", _("recipient private URL key")),
    ]

    def get_extra(self) -> Dict[str, Any]:
        extra = super().get_extra()
        extra['url'] = self.request.build_absolute_uri(reverse_tournament('privateurls-person-index', self.tournament, kwargs={'url_key': '0'}))[:-2]
        return extra

    def get_table(self) -> TabbycatTableBuilder:
        table = super().get_table()

        data = []
        for p in self.get_queryset():
            cell = {
                'text': escape(p.url_key) or _("no URL"),
                'class': 'small' if p.url_key else 'small text-warning',
            }
            if p.url_key:
                cell['link'] = self.request.build_absolute_uri(
                    reverse_tournament('privateurls-person-index', self.tournament, kwargs={'url_key': p.url_key}))
            data.append(cell)

        table.add_column({'key': 'url', 'tooltip': _("URL Key"), 'icon': 'terminal'}, data)

        return table


class PersonIndexView(SingleObjectByRandomisedUrlMixin, PersonalizablePublicTournamentPageMixin, VueTableTemplateView):
    template_name = 'private_url_landing.html'
    model = Person

    slug_field = 'url_key'
    slug_url_kwarg = 'url_key'

    table_title = _("Debates")

    def is_page_enabled(self, tournament: 'Tournament') -> bool:
        return True

    def get_queryset(self) -> 'QuerySet[Person]':
        return self.model.objects.filter(
            Q(adjudicator__tournament=self.tournament) | Q(speaker__team__tournament=self.tournament)).prefetch_related(
            Prefetch('speaker__categories', queryset=SpeakerCategory.objects.filter(public=True)))

    def get_table(self) -> TabbycatTableBuilder:
        if hasattr(self.object, 'adjudicator'):
            return AdjudicatorDebateTable.get_table(self, self.object.adjudicator)
        else:
            return TeamDebateTable.get_table(self, self.object.speaker.team)

    def _missing_team_feedback(self, team):
        progress = FeedbackProgressForTeam(team, self.tournament)
        submit_url = reverse_tournament(
            'adjfeedback-public-add-from-team-randomised', self.tournament,
            kwargs={'url_key': self.object.url_key},
        )
        groups = {}
        for tracker in sorted(progress.expected_trackers(), key=lambda tracker: tracker.round.seq):
            round = tracker.round
            # Match the visibility restrictions of the participant feedback form.
            if (round.draw_status != Round.Status.RELEASED or
                    round.seq > self.tournament.current_round_seq_limit or tracker.count > 0):
                continue

            targets = tracker.acceptable_targets()
            url = submit_url
            if len(targets) == 1:
                url += '?' + urlencode({'target': f'{tracker.source.debate_id}-{targets[0].pk}'})
            group = groups.setdefault(round.pk, {'round': round, 'items': []})
            group['items'].append({
                'target_names': [name_with_online_status_text(target, target.get_public_name(self.tournament)) for target in targets],
                'orallist_choice': progress.expect_orallists and len(targets) > 1,
                'url': url,
            })
        return list(groups.values())

    def _solo_debate_team(self, debate):
        return next((dt for dt in debate.debateteam_set.all() if dt.side != DebateSide.BYE), None)

    def _solo_debate_speaker_name(self, debate):
        debate_team = self._solo_debate_team(debate)
        if debate_team is None:
            return debate.matchup

        speakers = sorted(debate_team.team.speaker_set.all(), key=lambda sp: sp.name)
        speaker = speakers[0] if speakers else None
        return speaker.get_public_name(self.tournament) if speaker else debate_team.team.short_name

    def _solo_debate_side_name(self, debate):
        debate_team = self._solo_debate_team(debate)
        if debate_team is None:
            return ""
        return get_side_name(self.tournament, debate_team.side, 'full').capitalize()

    def _solo_speech_chair_allocations(self, debateadjudications):
        return [dadj for dadj in debateadjudications if dadj.type == dadj.TYPE_CHAIR]

    def _solo_adjudicator_side_summaries(self, debateadjudications):
        grouped = {}
        for dadj in debateadjudications:
            debate_team = self._solo_debate_team(dadj.debate)
            if debate_team is None:
                continue

            group = grouped.setdefault(debate_team.side, {
                'side': get_side_name(self.tournament, debate_team.side, 'full').capitalize(),
                'speakers': [],
            })
            group['speakers'].append(self._solo_debate_speaker_name(dadj.debate))

        summaries = []
        for side, group in sorted(grouped.items()):
            summaries.append({
                'side': group['side'],
                'count': len(group['speakers']),
                'speakers': format_html_join(", ", "{}", ((speaker,) for speaker in group['speakers'])),
            })
        return summaries

    def _adjudicator_ballot_actions(self, debateadjudications):
        debateadjudications = list(debateadjudications)
        latest_ballots = {}
        ballot_submissions = BallotSubmission.objects.filter(
            debate_id__in=[dadj.debate_id for dadj in debateadjudications],
            participant_submitter=self.object,
            discarded=False,
        ).order_by('debate_id', '-version')

        for ballot in ballot_submissions:
            latest_ballots.setdefault(ballot.debate_id, ballot)

        actions = []
        for dadj in debateadjudications:
            if dadj.type != dadj.TYPE_CHAIR:
                continue

            debate = dadj.debate
            ballot = latest_ballots.get(debate.id)
            if ballot:
                continue

            speaker_name = self._solo_debate_speaker_name(debate)
            side_name = self._solo_debate_side_name(debate)

            actions.append({
                'url': reverse_round(
                    'results-public-ballotset-new-randomised-debate',
                    debate.round,
                    kwargs={'url_key': self.object.url_key, 'debate_id': debate.id},
                ),
                'text': format_html(
                    _("{action}: {round} - {speaker} ({side})"),
                    action=_("Submit Ballot"),
                    round=debate.round.name,
                    speaker=speaker_name,
                    side=side_name,
                ),
                'subtext': "",
                'to_complete': False,
                'type': 'primary',
            })
        return actions

    def get_context_data(self, **kwargs) -> Dict[str, Any]:
        self.object = self.get_object()
        t = self.tournament

        draw_released = False
        kwargs['show_missing_team_feedback'] = False
        try:
            checkin_id = PersonIdentifier.objects.get(person=self.object)
            kwargs['checkins_used'] = True
            kwargs['identifier'] = checkin_id

            checkins = get_unexpired_checkins(t, 'checkin_window_people')

            try:
                kwargs['event'] = checkins.filter(identifier=checkin_id).first()
            except ObjectDoesNotExist:
                kwargs['event'] = False
        except ObjectDoesNotExist:
            kwargs['checkins_used'] = False

        if hasattr(self.object, 'adjudicator'):
            debateadjudications = BaseRecordView.allocations_set(self.object.adjudicator, False, self.tournament)
            if debateadjudications is not None:
                debateadjudications = debateadjudications.select_related(
                    'debate__round',
                    'debate__venue',
                ).prefetch_related(
                    'debate__debateteam_set__team__speaker_set',
                )
            if (debateadjudications is not None and
                    self.tournament.pref('solo_speech_format') and self.tournament.pref('teams_in_debate') == 1):
                debateadjudications = self._solo_speech_chair_allocations(debateadjudications)
                kwargs['solo_adjudicator_side_summaries'] = self._solo_adjudicator_side_summaries(debateadjudications)
            kwargs['debateadjudications'] = debateadjudications
            actions_source = debateadjudications if debateadjudications is not None else []
            kwargs['adjudicator_ballot_actions'] = self._adjudicator_ballot_actions(actions_source)
            draw_released = t.current_round.draw_status == Round.Status.RELEASED
        else:
            team = self.object.speaker.team
            if (t.pref('show_missing_team_feedback') and
                    t.pref('participant_feedback') == 'private-urls' and t.pref('feedback_from_teams') != 'no-one'):
                kwargs['show_missing_team_feedback'] = True
                groups = self._missing_team_feedback(team)
                kwargs['missing_team_feedback_rounds'] = groups
                kwargs['missing_team_feedback_count'] = sum(len(group['items']) for group in groups)
            kwargs['debateteams'] = BaseRecordView.allocations_set(team, False, self.tournament)
            draw_released = t.current_round.draw_status in [
                Round.Status.TEAMS_RELEASED,
                Round.Status.RELEASED,
            ]

            if invitation := team.invitation_set.first():
                kwargs['speaker_invite_link'] = self.request.build_absolute_uri(
                    reverse_tournament('reg-create-speaker', self.tournament, kwargs={'pk': team.pk}) + '?key=' + invitation.url_key,
                )

        kwargs['draw_released'] = draw_released
        # A tournament is "done" once every round has been marked as completed
        # (same condition as the "you're done with the tournament" message).
        kwargs['tournament_completed'] = (
            t.round_set.exists() and not t.round_set.filter(completed=False).exists())
        kwargs['feedback_pref'] = t.pref('participant_feedback') == 'private-urls'
        kwargs['ballots_pref'] = t.pref('participant_ballots') == 'private-urls'
        kwargs['vapid_application_server_key'] = settings.PUSH_NOTIFICATIONS_SETTINGS['application_server_key']

        return super().get_context_data(**kwargs)
