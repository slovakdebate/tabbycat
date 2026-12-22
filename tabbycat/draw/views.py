import datetime
import json
import logging
import unicodedata
from itertools import combinations, product
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import DatabaseError, transaction
from django.db.models import OuterRef, Subquery
from django.http import HttpResponseRedirect, JsonResponse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import get_current_timezone_name
from django.utils.translation import gettext as _, gettext_lazy, ngettext, override
from django.views.generic.base import TemplateView, View
from django.views.generic.edit import FormView

from actionlog.mixins import LogActionMixin
from actionlog.models import ActionLogEntry
from adjallocation.models import DebateAdjudicator, PreformedPanel, PreformedPanelAdjudicator
from adjallocation.utils import adjudicator_conflicts_display
from availability.utils import annotate_availability
from draw.generator.powerpair import BasePowerPairedDrawGenerator
from notifications.models import BulkNotification
from notifications.views import RoundTemplateEmailCreateView
from options.preferences import BPPositionCost
from options.utils import use_team_code_names
from participants.models import Adjudicator, Speaker, Team
from participants.prefetch import populate_win_counts
from participants.utils import get_side_history
from standings.base import StandingsError
from standings.teams import TeamStandingsGenerator
from standings.views import BaseStandingsView
from tournaments.mixins import CurrentRoundMixin, DebateDragAndDropMixin, OptionalAssistantTournamentPageMixin, PublicTournamentPageMixin, RoundMixin, TournamentMixin
from tournaments.models import Round
from tournaments.utils import get_side_name
from users.permissions import Permission
from utils.misc import add_query_string_parameter, reverse_round, reverse_tournament
from utils.mixins import AdministratorMixin
from utils.tables import TabbycatTableBuilder
from utils.views import PostOnlyRedirectView, VueTableTemplateView
from venues.allocator import allocate_venues
from venues.models import VenueConstraint
from venues.utils import venue_conflicts_display

from .dbutils import delete_round_draw
from .forms import ConfirmDrawDeletionForm, SideAllocationByeOverrideForm, SideAllocationGenerateForm, SideAllocationManualForm
from .generator import DrawFatalError, DrawUserError
from .generator.common import DrawOptionError
from .manager import DrawManager
from .models import ByeTeamOverride, Debate, DebateTeam, get_effective_side_allocation_mode, TeamSideAllocation
from .prefetch import populate_history
from .serializers import EditDebateTeamsDebateSerializer, EditDebateTeamsTeamSerializer
from .side_allocation_display import get_team_navigation
from .side_allocations import (generate_all_affirmation_allocations, generate_all_negation_allocations,
    generate_opposite_allocations, generate_random_allocations, get_bye_override_team, get_round_team_groups,
    replace_bye_override, replace_round_allocations, SideAllocationError, summarize_allocations)
from .tables import AdminDrawTableBuilder, PositionBalanceReportDrawTableBuilder, PositionBalanceReportSummaryTableBuilder, PublicDrawTableBuilder
from .types import DebateSide
from .utils import opposite_side

logger = logging.getLogger(__name__)


class BaseDisplayDrawTableView(TournamentMixin, VueTableTemplateView):
    """Base class for views showing a draw table to the public in some way.
    Subclasses are *not* necessarily public views; they may be admin/assistant
    views intended to facilitate displaying the draw in the general assembly
    room. Since, whether a public, assistant or admin view, the content on it
    is intended for consumption by the public, the table is always built as if
    it were a public view."""

    template_name = 'draw_display_by.html'
    sort_key = 'venue'
    page_emoji = '👏'
    empty_table_title = gettext_lazy("No debates in this round")

    @property
    def rounds(self):
        raise NotImplementedError  # leave for subclasses

    def get_page_title(self):
        if len(self.rounds) == 1:
            return _("Draw for %(round)s") % {'round': self.rounds[0].name}
        else:
            return _("Draws for Current Rounds")

    def get_page_subtitle(self):
        if len(self.rounds) == 1 and getattr(self.rounds[0], 'starts_at', None):
            return _("debates start at %(time)s (in %(time_zone)s)") % {
                     'time': self.rounds[0].starts_at.astimezone(ZoneInfo(get_current_timezone_name())).strftime('%H:%M'),
                     'time_zone': get_current_timezone_name()}
        elif any(getattr(r, 'starts_at', None) for r in self.rounds):
            return _("start times in time zone: %(time_zone)s") % {'time_zone': get_current_timezone_name()}
        else:
            return ""

    def populate_table(self, debates, table, highlight=(), round=None):
        table.add_debate_venue_columns(debates)
        table.add_debate_scheduled_at_column_if_needed(debates)
        table.add_debate_team_columns(debates, highlight)
        table.add_debate_adjudicators_column(debates, show_splits=False)

    @classmethod
    def get_debates_for_round(cls, round):
        """Not used if the `get_debates()` method is defined. Overridden by
        `PublicDrawMixin` to blank the table if the round hasn't been
        released."""
        return round.debate_set_with_prefetches()

    def get_tables(self):

        # If the view has debates specified specifically, use those in a single table
        if hasattr(self, 'get_debates'):
            table = PublicDrawTableBuilder(view=self, sort_key=self.sort_key,
                    admin=False, empty_title=self.empty_table_title)
            self.populate_table(self.get_debates(), table, round=None)
            return [table]

        # If there's only one round, use that in a single table
        if len(self.rounds) == 1:
            table = PublicDrawTableBuilder(view=self, sort_key=self.sort_key,
                    admin=False, empty_title=self.empty_table_title)
            debates = self.get_debates_for_round(self.rounds[0])
            self.populate_table(debates, table, round=self.rounds[0])
            return [table]

        tables = []
        for r in self.tournament.current_rounds:
            debates = self.get_debates_for_round(r)
            if r.starts_at:
                subtitle = ngettext(
                    "debate starts at %(time)s",
                    "debates start at %(time)s",
                    debates.count(),
                ) % {'round_name': r.name, 'time': r.starts_at.astimezone(ZoneInfo(get_current_timezone_name())).strftime('%H:%M')}
            else:
                subtitle = ""
            table = PublicDrawTableBuilder(view=self, sort_key=self.sort_key,
                admin=False, title=r.name, subtitle=subtitle,
                empty_title=self.empty_table_title)
            self.populate_table(debates, table, round=r)
            tables.append(table)

        return tables


class BaseDisplayDrawForSpecificRoundTableView(RoundMixin, BaseDisplayDrawTableView):

    @property
    def rounds(self):
        return [self.round]

    def get_page_subtitle(self):
        # Skip the RoundMixin implementation
        return BaseDisplayDrawTableView.get_page_subtitle(self)

    def get_context_data(self, **kwargs):
        kwargs["round"] = self.round
        return super().get_context_data(**kwargs)


class BaseDisplayDrawForCurrentRoundsTableView(BaseDisplayDrawTableView):

    tables_orientation = 'rows'

    @property
    def rounds(self):
        return self.tournament.current_rounds


# ==============================================================================
# Viewing Draw (Public)
# ==============================================================================


class PublicDrawMixin(PublicTournamentPageMixin):
    """Governs permissions, particularly those relating to draw release."""

    empty_table_title = gettext_lazy("The draw for this round hasn't been released.")

    @cached_property
    def draws_available(self):
        return any(r.draw_released_for_public for r in self.rounds)

    @classmethod
    def get_debates_for_round(cls, round):
        if not round.draw_released_for_public:
            return Debate.objects.none()
        return super().get_debates_for_round(round)

    def populate_table(self, debates, table, highlight=(), round=None):
        table.add_debate_venue_columns(debates)
        table.add_debate_scheduled_at_column_if_needed(debates)
        table.add_debate_team_columns(debates, highlight)

        if getattr(round, 'draw_status', None) == Round.Status.RELEASED or (len(self.rounds) > 0 and all(r.draw_status == Round.Status.RELEASED for r in self.rounds)):
            table.add_debate_adjudicators_column(debates, show_splits=False)

    def get_template_names(self):
        if not self.draws_available:
            return ['draw_not_released.html']
        return super().get_template_names()

    def get_tables(self):
        if not self.draws_available:
            return []
        return super().get_tables()

    def get_page_emoji(self):
        if not self.draws_available:
            return '😴'
        return super().get_page_emoji()

    def get_page_subtitle(self):
        if not self.draws_available:
            return ""
        return super().get_page_subtitle()


class PublicDrawForRoundView(PublicDrawMixin, BaseDisplayDrawForSpecificRoundTableView):

    def is_page_enabled(self, tournament):
        return tournament.pref('public_draw') == 'all-released'


class PublicDrawForCurrentRoundsView(PublicDrawMixin, BaseDisplayDrawForCurrentRoundsTableView):

    def is_page_enabled(self, tournament):
        return tournament.pref('public_draw') == 'current'


# ==============================================================================
# Viewing Draw (Briefing Room)
# ==============================================================================

class BriefingRoomDrawTableMixin:
    """Mixin for views that get projected in the briefing room, to be accessed
    only by admins and assistants."""

    def get_context_data(self, **kwargs):
        kwargs['no_popovers'] = True
        return super().get_context_data(**kwargs)


class BriefingRoomDrawByVenueTableMixin(BriefingRoomDrawTableMixin):
    # inherit everything, this class is kept in code for ease of reading
    pass


class BriefingRoomDrawByTeamTableMixin(BriefingRoomDrawTableMixin):

    sort_key = '' # Leave with default sort order

    def populate_table(self, debates, table, round=None):
        # unicodedata.normalize gets accented characters (e.g. "Éothéod") to sort correctly
        byes = [d for d in debates if d.is_bye]
        debates = [d for d in debates if not d.is_bye]

        draw_by_team = []
        for debate, side in product(debates, self.tournament.sides):
            try:
                draw_by_team.append((debate, debate.get_team(side)))
            except (IndexError, ObjectDoesNotExist, MultipleObjectsReturned):
                continue
        draw_by_team.extend([(debate, debate.get_team(DebateSide.BYE)) for debate in byes])
        draw_by_team.sort(key=lambda x: unicodedata.normalize('NFKD', table._team_short_name(x[1])))

        if len(draw_by_team) == 0:
            debates, teams = [], []  # next line can't unpack if draw_by_team is empty
        else:
            debates, teams = zip(*draw_by_team)
        super().populate_table(debates, table, highlight=teams, round=round)


class AdminDrawDisplayForSpecificRoundByVenueView(AdministratorMixin,
        BriefingRoomDrawByVenueTableMixin, BaseDisplayDrawForSpecificRoundTableView):
    view_permission = Permission.VIEW_BRIEFING_DRAW


class AdminDrawDisplayForSpecificRoundByTeamView(AdministratorMixin,
        BriefingRoomDrawByTeamTableMixin, BaseDisplayDrawForSpecificRoundTableView):
    view_permission = Permission.VIEW_BRIEFING_DRAW


class AdminDrawDisplayForCurrentRoundsByVenueView(AdministratorMixin,
        BriefingRoomDrawByVenueTableMixin, BaseDisplayDrawForCurrentRoundsTableView):
    view_permission = Permission.VIEW_BRIEFING_DRAW


class AdminDrawDisplayForCurrentRoundsByTeamView(AdministratorMixin,
        BriefingRoomDrawByTeamTableMixin, BaseDisplayDrawForCurrentRoundsTableView):
    view_permission = Permission.VIEW_BRIEFING_DRAW


class AssistantDrawDisplayForSpecificRoundByVenueView(OptionalAssistantTournamentPageMixin,
        BriefingRoomDrawByVenueTableMixin, BaseDisplayDrawForSpecificRoundTableView):
    assistant_page_permissions = ['all_areas', 'results_draw']

    def is_page_enabled(self, tournament):
        return self.round.is_current and super().is_page_enabled(tournament)


class AssistantDrawDisplayForSpecificRoundByTeamView(OptionalAssistantTournamentPageMixin,
        BriefingRoomDrawByTeamTableMixin, BaseDisplayDrawForSpecificRoundTableView):
    assistant_page_permissions = ['all_areas', 'results_draw']

    def is_page_enabled(self, tournament):
        return self.round.is_current and super().is_page_enabled(tournament)


class AssistantDrawDisplayForCurrentRoundsByVenueView(OptionalAssistantTournamentPageMixin,
        BriefingRoomDrawByVenueTableMixin, BaseDisplayDrawForCurrentRoundsTableView):
    assistant_page_permissions = ['all_areas', 'results_draw']


class AssistantDrawDisplayForCurrentRoundsByTeamView(OptionalAssistantTournamentPageMixin,
        BriefingRoomDrawByTeamTableMixin, BaseDisplayDrawForCurrentRoundsTableView):
    assistant_page_permissions = ['all_areas', 'results_draw']


# ==============================================================================
# Draw Alerts Utilities (Admin)
# ==============================================================================

class AdminDrawUtilitiesMixin:
    """Shared between the admin draw and admin display pages."""

    def get_draw(self):
        if not hasattr(self, '_draw'):
            self._draw = self.round.debate_set_with_prefetches(ordering=('room_rank',),
                    institutions=True, venues=True)
        return self._draw

    @cached_property
    def adjudicator_conflicts(self):
        return adjudicator_conflicts_display(self.get_draw())

    @cached_property
    def venue_conflicts(self):
        return venue_conflicts_display(self.get_draw())

    def get_context_data(self, **kwargs):
        # Need to call super() first, so that get_table() can populate
        # self.venue_conflicts and self.adjudicator_conflicts.
        data = super().get_context_data(**kwargs)

        def _count(conflicts):
            return [len([x for x in c if x[0] != 'success']) > 0 for c in conflicts.values()].count(True)

        data['debates_with_adj_conflicts'] = _count(self.adjudicator_conflicts)
        data['debates_with_venue_conflicts'] = _count(self.venue_conflicts)
        data['active_adjs'] = self.round.active_adjudicators.count()
        data['debates_in_round'] = self.round.debate_set.count()
        data['preformed_panels_in_round'] = self.round.preformedpanel_set.count()
        if hasattr(self, 'highlighted_cells_exist'):
            data['highlighted_cells_exist'] = self.highlighted_cells_exist
        data['expected_nmotions'] = 3 if self.tournament.pref('enable_motions') else (self.round.motion_set.count() or 1)
        data['has_info_slides'] = self.round.motion_set.exclude(info_slide='').exists()
        return data


# ==============================================================================
# Draw Display Index (Admin)
# ==============================================================================

class BaseDrawDisplayIndexView(AdminDrawUtilitiesMixin, RoundMixin, TemplateView):
    pass


class AdminDrawDisplayView(AdministratorMixin, BaseDrawDisplayIndexView):
    template_name = 'draw_display_admin.html'
    view_permission = True


class AssistantDrawDisplayView(CurrentRoundMixin, OptionalAssistantTournamentPageMixin, BaseDrawDisplayIndexView):
    template_name = 'draw_display_assistant.html'
    assistant_page_permissions = ['all_areas', 'results_draw']


class EmailAdjudicatorAssignmentsView(RoundTemplateEmailCreateView):
    page_subtitle = _("Adjudicator Assignments")

    event = BulkNotification.EventType.ADJ_DRAW
    subject_template = 'adj_email_subject'
    message_template = 'adj_email_message'

    round_redirect_pattern_name = 'draw-display'
    template_variables = RoundTemplateEmailCreateView.template_variables + [
        ("ROUND", gettext_lazy("round name")),
        ("VENUE", gettext_lazy("assigned venue name")),
        ("PANEL", gettext_lazy("all adjudicators in the panel with positions")),
        ("DRAW", gettext_lazy("team matchup in the debate")),
        ("POSITION", gettext_lazy("recipient adjudicator's position")),
        ("URL", gettext_lazy("link to the recipient's private URL")),
    ]

    dadj_type_display = dict(DebateAdjudicator.TYPE_CHOICES)

    def get_extra(self):
        extra = super().get_extra()
        extra['url'] = self.request.build_absolute_uri(
            reverse_tournament('privateurls-person-index', self.tournament, kwargs={'url_key': '0'}))[:-2]
        return extra

    def get_person_type(self, person, **kwargs):
        return person.position

    def get_table(self):
        table = super().get_table()

        table.add_column({'key': 'pos', 'title': _("Position")}, [{
            'text': self.dadj_type_display[p.position],
        } for p in self.get_queryset()])

        return table

    def get_queryset(self):
        return Adjudicator.objects.filter(debateadjudicator__debate__round=self.round).annotate(
            position=Subquery(DebateAdjudicator.objects.filter(adjudicator_id=OuterRef('pk'), debate__round=self.round).values('type')[:1]),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['categories'] = [
            {'id': pos, 'name': d} for pos, d in DebateAdjudicator.TYPE_CHOICES
        ]
        return context


class EmailTeamAssignmentsView(RoundTemplateEmailCreateView):
    page_subtitle = _("Team Pairings")

    event = BulkNotification.EventType.TEAM_DRAW
    subject_template = 'team_draw_email_subject'
    message_template = 'team_draw_email_message'

    round_redirect_pattern_name = 'draw-display'
    template_variables = RoundTemplateEmailCreateView.template_variables + [
        ("ROUND", gettext_lazy("round name")),
        ("VENUE", gettext_lazy("assigned venue name")),
        ("PANEL", gettext_lazy("adjudicator panel for the debate")),
        ("DRAW", gettext_lazy("team matchup in the debate")),
        ("TEAM", gettext_lazy("recipient team name")),
        ("SIDE", gettext_lazy("recipient team side")),
    ]

    def get_queryset(self):
        return Speaker.objects.filter(team__debateteam__debate__round=self.round).select_related('team')


# ==============================================================================
# Draw Creation (Admin)
# ==============================================================================

class AdminDrawView(RoundMixin, AdministratorMixin, AdminDrawUtilitiesMixin, VueTableTemplateView):
    detailed = False

    view_permission = Permission.VIEW_ADMIN_DRAW

    def get_page_title(self):
        round = self.round
        self.page_emoji = '👀'
        if round.draw_status == Round.Status.NONE:
            title = _("No Draw")
        elif round.draw_status == Round.Status.DRAFT:
            title = _("Draft Draw")
        elif round.draw_status in [Round.Status.CONFIRMED, Round.Status.TEAMS_RELEASED, Round.Status.RELEASED]:
            self.page_emoji = '👏'
            title = _("Draw")
        else:
            logger.error("Unrecognised draw status: %s", round.draw_status)
            title = _("Draw")
        return title % {'round': round.name}

    def get_bp_position_balance_table(self):
        draw = self.get_draw()
        teams = Team.objects.filter(debateteam__debate__round=self.round)
        side_histories_before = get_side_history(teams, self.tournament.sides, self.round.prev.seq)
        side_histories_now = get_side_history(teams, self.tournament.sides, self.round.seq)
        metrics = self.tournament.pref('team_standings_precedence')
        pullup_penalty = self.tournament.pref('draw_pullup_penalty')
        extra_metrics = ['npullups'] if pullup_penalty > 0 else []
        generator = TeamStandingsGenerator(metrics[0:1], (), extra_metrics=extra_metrics, for_draw=True)
        standings = generator.generate(teams, round=self.round.prev)
        draw_table = PositionBalanceReportDrawTableBuilder(view=self)
        draw_table.build(draw, teams, side_histories_before, side_histories_now, standings)
        self.highlighted_cells_exist = any(draw_table.get_imbalance_category(team) is not None for team in teams)
        return draw_table

    def get_standard_table(self):
        r = self.round

        if r.is_break_round:
            sort_key = "room-rank"
            sort_order = 'asc'
        else:
            sort_key = "bracket"
            sort_order = 'desc'

        table = AdminDrawTableBuilder(view=self, sort_key=sort_key,
                                      sort_order=sort_order,
                                      empty_title=_("No debates in this round"))

        draw = self.get_draw()
        populate_history(draw)

        if r.is_break_round:
            table.add_room_rank_columns(draw)
        else:
            table.add_debate_bracket_columns(draw)

        table.add_debate_venue_columns(draw, for_admin=True)
        table.add_debate_scheduled_at_column_if_needed(draw)
        table.add_debate_team_columns(draw)

        # For draw details and draw draft pages
        standings = None
        if r.draw_status == Round.Status.DRAFT or self.detailed:
            if r.prev:
                teams = Team.objects.filter(debateteam__debate__round=r)
                metrics = self.tournament.pref('team_standings_precedence')

                if self.tournament.pref('teams_in_debate') == 2:
                    pullup_metric = BasePowerPairedDrawGenerator.PULLUP_RESTRICTION_METRICS[self.tournament.pref('draw_pullup_restriction')]
                else:
                    pullup_metric = None

                # subrank only makes sense if there's a second metric to rank on
                rankings = ('rank', 'subrank') if len(metrics) > 1 else ('rank',)
                extra_metrics = []
                if pullup_metric and pullup_metric not in metrics:
                    extra_metrics.append(pullup_metric)
                if 'npullups' not in metrics and 'npullups' not in extra_metrics:
                    extra_metrics.append('npullups')
                if (
                    self.tournament.pref('draw_odd_bracket') in ('pullup_lowest_ds_rank', 'pullup_lowest_ds_rank_npulls') and
                    'draw_strength_rank' not in extra_metrics
                ):
                    extra_metrics.append('draw_strength_rank')
                generator = TeamStandingsGenerator(metrics, rankings, extra_metrics=tuple(extra_metrics), for_draw=True)
                standings = generator.generate(teams, round=r.prev)
                if not r.is_break_round:
                    table.add_debate_ranking_columns(draw, standings)
                else:
                    self._add_break_rank_columns(table, draw, r.break_category)
                table.add_debate_metric_columns(draw, standings)
                table.add_debate_side_history_columns(draw, r.prev)
            elif r.draw_type == Round.DrawType.SEEDED:
                table.add_debate_seed_columns(draw)
        else:
            table.add_debate_adjudicators_column(draw, show_splits=False, for_admin=True)

        table.add_draw_conflicts_columns(draw, self.venue_conflicts, self.adjudicator_conflicts, standings)

        if not r.is_break_round:
            table.highlight_column = 0  # Highlight based on first column (bracket)

        return table

    def get_table(self):
        r = self.round
        if r.draw_status == Round.Status.NONE:
            return TabbycatTableBuilder(view=self)  # blank
        elif self.tournament.pref('teams_in_debate') == 4 and \
                r.draw_status == Round.Status.DRAFT and r.prev is not None and \
                not r.is_break_round and r.draw_type != Round.DrawType.ROUNDROBIN:
            return self.get_bp_position_balance_table()
        else:
            return self.get_standard_table()

    def _add_break_rank_columns(self, table, draw, category):
        for side in self.tournament.sides:
            # Translators: e.g. "Affirmative: Break rank"
            tooltip = _("%(side)s: Break rank") % {
                'side': get_side_name(self.tournament, side, 'full'),
            }
            tooltip = tooltip.capitalize()
            # Translators: "BR" stands for "Break rank"
            key = format_html("{}<br>{}", get_side_name(self.tournament, side, 'abbr'), _("BR"))

            table.add_column(
                {'tooltip': tooltip, 'key': key, 'text': key},
                [d.get_team(side).break_rank_for_category(category) for d in draw],
            )

    def get_template_names(self):
        if self.round.draw_status == Round.Status.NONE:
            return ["draw_status_none.html"]
        elif self.round.draw_status == Round.Status.DRAFT:
            return ["draw_status_draft.html"]
        elif self.round.draw_status in [Round.Status.CONFIRMED, Round.Status.TEAMS_RELEASED, Round.Status.RELEASED]:
            return ["draw_status_confirmed.html"]
        else:
            logger.error("Unrecognised draw status: %s", self.round.draw_status)
            return ["base.html"]


class AdminDrawWithDetailsView(AdminDrawView):
    detailed = True
    page_emoji = '👀'
    use_template_subtitle = False  # Use the "for Round n" subtitle

    def get_page_title(self):
        return _("Draw with Details")

    def get_template_names(self):
        return ["draw_subpage.html"]


class PositionBalanceReportView(RoundMixin, AdministratorMixin, VueTableTemplateView):
    page_emoji = "⚖"
    page_title = _("Position Balance Report")
    tables_orientation = 'rows'

    def get_context_data(self, **kwargs):
        kwargs['cost_func'] = self.get_position_cost_function_str()
        return super().get_context_data(**kwargs)

    def get_position_cost_function_str(self):
        cost_func = self.tournament.pref('bp_position_cost')
        if cost_func == 'entropy':
            renyi_order = self.tournament.pref('bp_renyi_order')
            cost_func_str = _("Rényi entropy of order %(order)s" % {'order': renyi_order})
            if renyi_order == 1:
                # Translators: This is appended to the string "Rényi entropy of order 1.0"
                cost_func_str += _(" (<i>i.e.</i>, Shannon entropy)")
            return mark_safe(cost_func_str)
        else:
            for k, v in BPPositionCost.choices:
                if k == cost_func:
                    return v
            else:
                logger.error("Unknown position cost function option: %s", cost_func)
                return "Unknown"  # don't translate, should never happen

    def get_tables(self):
        if self.tournament.pref('teams_in_debate') != 4:
            logger.warning("Tried to access position balance report for a non-BP tournament")
            return []
        if self.round.prev is None:
            logger.warning("Tried to access position balance report for first round")
            return []
        if self.round.is_break_round:
            logger.warning("Tried to access position balance report for a break round")
            return []

        draw = self.round.debate_set_with_prefetches(ordering=('room_rank',), institutions=True)
        teams = Team.objects.filter(debateteam__debate__round=self.round)
        side_histories_before = get_side_history(teams, self.tournament.sides, self.round.prev.seq)
        side_histories_now = get_side_history(teams, self.tournament.sides, self.round.seq)
        metrics = self.tournament.pref('team_standings_precedence')
        pullup_penalty = self.tournament.pref('draw_pullup_penalty')
        extra_metrics = ['npullups'] if pullup_penalty > 0 else []
        generator = TeamStandingsGenerator(metrics[0:1], (), extra_metrics=extra_metrics, for_draw=True)
        standings = generator.generate(teams, round=self.round.prev)

        if pullup_penalty > 0:
            for team in teams:
                team.npullups = standings.get_standing(team).metrics.get('npullups', 0)

        summary_table = PositionBalanceReportSummaryTableBuilder(view=self,
                title=_("Teams with position imbalances"),
                empty_title=_("No teams with position imbalances! Hooray!") + " 😊")
        summary_table.build(draw, teams, side_histories_before, side_histories_now, standings)

        draw_table = PositionBalanceReportDrawTableBuilder(view=self, title=_("Annotated draw"))
        draw_table.build(draw, teams, side_histories_before, side_histories_now, standings)

        return [summary_table, draw_table]

    def get_template_names(self):
        # Show an error page if this isn't a BP tournament or if it's the first round
        if self.tournament.pref('teams_in_debate') != 4:
            return ['position_balance_nonbp.html']
        elif self.round.prev is None:
            return ['position_balance_round1.html']
        elif self.round.is_break_round:
            return ['position_balance_break.html']
        else:
            return ['position_balance.html']


# ==============================================================================
# Draw Status POSTS
# ==============================================================================

class DrawStatusEdit(LogActionMixin, AdministratorMixin, RoundMixin, PostOnlyRedirectView):
    round_redirect_pattern_name = 'draw'
    view_permission = Permission.GENERATE_DEBATE


class CreateDrawView(DrawStatusEdit):
    edit_permission = Permission.GENERATE_DEBATE
    action_log_type = ActionLogEntry.ActionType.DRAW_CREATE

    def post(self, request, *args, **kwargs):
        try:
            # Use atomic transaction with select_for_update to prevent race conditions
            with transaction.atomic():
                round_locked = Round.objects.select_for_update(nowait=True).get(pk=self.round.pk)

                if round_locked.draw_status != Round.Status.NONE:
                    messages.error(request, _("Could not create draw for %(round)s, there is already a draw!") % {'round': round_locked.name})
                    return super().post(request, *args, **kwargs)

                self.round = round_locked

                manager = DrawManager(self.round)
                manager.create()

        except DrawUserError as e:
            message = mark_safe(_(
                "<p>The draw could not be created, for the following reason: "
                "<em>%(message)s</em></p>",
            ) % {'message': escape(str(e))})
            if isinstance(e, DrawOptionError):
                draw_options_url = reverse_tournament('options-tournament-section', self.tournament, kwargs={'section': 'draw_rules'})
                message += format_html(
                    _('<p>Review the <a href="{}">draw rules</a> before trying again.</p>'),
                    draw_options_url,
                )
            else:
                message += mark_safe(_("<p>Please fix this issue before attempting to create the draw.</p>"))
            messages.error(request, message)
            logger.warning("User error creating draw: " + str(e), exc_info=True)
            return HttpResponseRedirect(reverse_round('availability-index', self.round))
        except DrawFatalError as e:
            messages.error(request, mark_safe(_(
                "<p>The draw could not be created, because the following error occurred: "
                "<em>%(message)s</em></p>\n"
                "<p>If this issue persists and you're not sure how to resolve it, please "
                "contact the developers.</p>",
            ) % {'message': str(e)}))
            logger.exception("Fatal error creating draw: " + str(e))
            return HttpResponseRedirect(reverse_round('availability-index', self.round))
        except StandingsError as e:
            message = _(
                "<p>The team standings could not be generated, because the following error occurred: "
                "<em>%(message)s</em></p>\n"
                "<p>Because generating the draw uses the current team standings, this "
                "prevents the draw from being generated.</p>",
            ) % {'message': str(e)}
            standings_options_url = reverse_tournament('options-tournament-section', self.tournament, kwargs={'section': 'standings'})
            instructions = BaseStandingsView.admin_standings_error_instructions % {'standings_options_url': standings_options_url}
            messages.error(request, mark_safe(message + instructions))
            logger.exception("Error generating standings for draw: " + str(e))
            return HttpResponseRedirect(reverse_round('availability-index', self.round))
        except DatabaseError:
            messages.error(request, _("The draw could not be created, because another user was also creating a draw."))
            return HttpResponseRedirect(reverse_round('availability-index', self.round))

        relevant_adj_venue_constraints = VenueConstraint.objects.filter(
                adjudicator__in=self.tournament.relevant_adjudicators)
        if not relevant_adj_venue_constraints.exists():
            allocate_venues(self.round)
        else:
            messages.warning(request, _("Rooms were not auto-allocated because there are one or more adjudicator room constraints. "
                "You should run room allocations after allocating adjudicators."))

        self.log_action()
        return super().post(request, *args, **kwargs)


class ConfirmDrawCreationView(DrawStatusEdit):
    edit_permission = Permission.GENERATE_DEBATE
    action_log_type = ActionLogEntry.ActionType.DRAW_CONFIRM

    def post(self, request, *args, **kwargs):
        if self.round.draw_status != Round.Status.DRAFT:
            if self.round.draw_status == Round.Status.NONE:
                messages.error(request, _("There is no draw."))
            else:
                messages.info(request, _("The draw had already been confirmed."))
            return HttpResponseRedirect(reverse_round('draw', self.round))

        self.round.draw_status = Round.Status.CONFIRMED
        self.round.save()
        self.log_action()
        return super().post(request, *args, **kwargs)


class ConfirmDrawRegenerationView(LogActionMixin, AdministratorMixin, RoundMixin, FormView):
    template_name = "draw_confirm_regeneration.html"
    view_permission = Permission.DELETE_DEBATE
    edit_permission = Permission.DELETE_DEBATE
    form_class = ConfirmDrawDeletionForm

    action_log_type = ActionLogEntry.ActionType.DRAW_REGENERATE
    round_redirect_pattern_name = 'availability-index'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['round'] = self.round
        return kwargs

    def form_valid(self, form):
        # If selected, overwrite preformed panels from current debates before deletion
        if form.cleaned_data.get('overwrite_preformed_panels'):
            self.round.preformedpanel_set.all().delete()
            debates = Debate.objects.filter(round=self.round).prefetch_related('debateadjudicator_set__adjudicator')
            for debate in debates:
                panel = PreformedPanel.objects.create(
                    round=self.round,
                    importance=float(debate.importance),
                    bracket_min=debate.bracket,
                    bracket_max=debate.bracket,
                    room_rank=debate.room_rank,
                    liveness=0,
                )
                for da in debate.debateadjudicator_set.all():
                    PreformedPanelAdjudicator.objects.create(
                        panel=panel,
                        adjudicator=da.adjudicator,
                        type=da.type,
                    )
            messages.success(self.request, _("Overwrote preformed panels with current panels."))

        delete_round_draw(self.round)
        messages.success(self.request, _("Deleted the draw. You can now recreate it as normal."))
        return super().form_valid(form)

    def get_success_url(self):
        return self.get_redirect_url()


class DrawReleaseView(DrawStatusEdit):
    edit_permission = Permission.RELEASE_DRAW
    action_log_type = ActionLogEntry.ActionType.DRAW_RELEASE
    round_redirect_pattern_name = 'draw-display'

    def post(self, request, *args, **kwargs):
        if self.round.draw_status not in [Round.Status.CONFIRMED, Round.Status.TEAMS_RELEASED]:
            if self.round.draw_status == Round.Status.RELEASED:
                messages.info(request, _("The draw has already been released."))
            else:
                messages.error(request, _("The draw must be confirmed before being released."))
            return HttpResponseRedirect(reverse_round('draw', self.round))

        self.round.draw_status = Round.Status.RELEASED
        self.round.save()
        self.log_action()

        if settings.ENABLE_PUSH_NOTIFICATIONS:
            transaction.on_commit(self.send_push_notifications, robust=True)

        messages.success(request, _("Released the draw."))
        return super().post(request, *args, **kwargs)

    def send_push_notifications(self):
        debates = self.round.debate_set.select_related('venue').prefetch_related(
            'venue__venuecategory_set', 'debateadjudicator_set__adjudicator__participantwebpushdevice_set',
            'debateteam_set__team__speaker_set__participantwebpushdevice_set',
        ).all()
        notification_title = _("%(tournament)s - %(round)s") % {'tournament': self.tournament.short_name, 'round': self.round.name}
        use_code_names = use_team_code_names(self.tournament, admin=False)
        for debate in debates:
            matchup = debate.matchup_codes if use_code_names else debate.matchup
            for d_adjudicator in debate.debateadjudicator_set.all():
                n = 1 if d_adjudicator.type == 'C' else 2
                for device in d_adjudicator.adjudicator.participantwebpushdevice_set.all():
                    with override(device.language or 'en'):
                        if debate.venue is None:
                            message = ngettext(
                                "You are the %(type)s, room to be announced: %(matchup)s",
                                "You are a %(type)s, room to be announced: %(matchup)s", n,
                            ) % {'type': d_adjudicator.get_type_display(), 'matchup': matchup}
                        else:
                            message = ngettext(
                                "You are the %(type)s in %(venue)s, adjudicating %(matchup)s",
                                "You are a %(type)s in %(venue)s, adjudicating %(matchup)s", n,
                            ) % {
                                'type': d_adjudicator.get_type_display(),
                                'venue': debate.venue.display_name,
                                'matchup': matchup,
                            }
                        device.send_message(
                            message=json.dumps({
                                "title": notification_title,
                                "message": message,
                                "url": self.request.build_absolute_uri(reverse_tournament(
                                    'privateurls-person-index', self.tournament, kwargs={'url_key': d_adjudicator.adjudicator.url_key},
                                )),
                            }),
                        )
            for d_team in debate.debateteam_set.all():
                for speaker in d_team.team.speaker_set.all():
                    for device in speaker.participantwebpushdevice_set.all():
                        with override(device.language or 'en'):
                            device.send_message(
                                message=json.dumps({
                                    "title": notification_title,
                                    "message": _("You are the %(type)s in %(venue)s, with %(matchup)s") % {
                                        'type': d_team.get_side_name(self.tournament),
                                        'venue': getattr(debate.venue, 'display_name', _('Room TBA')),
                                        'matchup': matchup,
                                    },
                                    "url": self.request.build_absolute_uri(reverse_tournament(
                                        'privateurls-person-index', self.tournament, kwargs={'url_key': speaker.url_key},
                                    )),
                                }),
                            )


class DrawTeamsReleaseView(DrawStatusEdit):
    edit_permission = Permission.RELEASE_DRAW
    action_log_type = ActionLogEntry.ActionType.DRAW_RELEASE
    round_redirect_pattern_name = 'draw-display'

    def post(self, request, *args, **kwargs):
        if self.round.draw_status != Round.Status.CONFIRMED:
            if self.round.draw_status in [Round.Status.TEAMS_RELEASED, Round.Status.RELEASED]:
                messages.info(request, _("The draw has already been released."))
            else:
                messages.error(request, _("The draw must be confirmed before being released."))
            return HttpResponseRedirect(reverse_round('draw', self.round))

        self.round.draw_status = Round.Status.TEAMS_RELEASED
        self.round.save()
        self.log_action()

        messages.success(request, _("Released the draw (teams only)."))
        return super().post(request, *args, **kwargs)


class DrawUnreleaseView(DrawStatusEdit):
    edit_permission = Permission.UNRELEASE_DRAW
    action_log_type = ActionLogEntry.ActionType.DRAW_UNRELEASE
    round_redirect_pattern_name = 'draw-display'

    def post(self, request, *args, **kwargs):
        if self.round.draw_status not in [Round.Status.RELEASED, Round.Status.TEAMS_RELEASED]:
            messages.info(request, _("The draw had been unreleased."))
            return HttpResponseRedirect(reverse_round('draw', self.round))

        self.round.draw_status = Round.Status.CONFIRMED
        self.round.save()
        self.log_action()
        messages.success(request, _("Unreleased the draw."))
        return super().post(request, *args, **kwargs)


class ConfirmAllSidesView(DrawStatusEdit):
    edit_permission = Permission.EDIT_ALLOCATESIDES
    action_log_type = ActionLogEntry.ActionType.SIDES_SAVE

    def post(self, request, *args, **kwargs):
        nconfirmed = self.round.debate_set.filter(sides_confirmed=False).update(sides_confirmed=True)
        if nconfirmed == 0:
            messages.info(request, _("Sides were already confirmed in all debates."))
            return super().post(request, *args, **kwargs)

        self.log_action()
        messages.success(request, ngettext(
            "Confirmed sides in %(count)d debate.",
            "Confirmed sides in %(count)d debates.",
            nconfirmed,
        ) % {'count': nconfirmed})
        return super().post(request, *args, **kwargs)


class SetRoundStartTimeView(DrawStatusEdit):
    edit_permission = Permission.EDIT_STARTTIME
    action_log_type = ActionLogEntry.ActionType.ROUND_START_TIME_SET
    round_redirect_pattern_name = 'draw-display'

    def post(self, request, *args, **kwargs):
        time_text = request.POST["start_time"]
        try:
            time = timezone.make_aware(datetime.datetime.strptime(time_text, "%Y-%m-%dT%H:%M"))
        except ValueError:
            messages.error(request, _("Sorry, \"%(input)s\" isn't a valid time. It must "
                           "be in 24-hour format, with a colon, for "
                           "example: \"13:57\".") % {'input': time_text})
            return super().post(request, *args, **kwargs)

        self.round.starts_at = time
        self.round.save()

        self.log_action()

        return super().post(request, *args, **kwargs)


# ==============================================================================
# Sides Editing and Viewing
# ==============================================================================

class BaseSideAllocationsView(TournamentMixin, VueTableTemplateView):

    page_title = gettext_lazy("Side Pre-Allocations")

    def get_table(self):
        teams = self.tournament.team_set.all()
        rounds = self.tournament.prelim_rounds()

        tsas = dict()
        for tsa in TeamSideAllocation.objects.filter(round__in=rounds):
            try:
                tsas[(tsa.team.id, tsa.round.seq)] = get_side_name(self.tournament, tsa.side, 'abbr')
            except ValueError:
                pass
        bye_overrides = {
            (override.team_id, override.round.seq): _("Bye")
            for override in ByeTeamOverride.objects.filter(round__in=rounds).select_related("round")
        }

        table = TabbycatTableBuilder(view=self)
        table.add_team_columns(teams)

        headers = [escape(round.abbreviation) for round in rounds]
        data = [[tsas.get((team.id, round.seq), bye_overrides.get((team.id, round.seq), "—")) for round in rounds] for team in teams]
        table.add_columns(headers, data)

        return table


class SideAllocationsView(AdministratorMixin, LogActionMixin, BaseSideAllocationsView):
    template_name = "side_allocations.html"
    page_title = gettext_lazy("Side Pre-Allocations")
    view_permission = Permission.EDIT_ALLOCATESIDES
    edit_permission = Permission.EDIT_ALLOCATESIDES
    action_log_type = ActionLogEntry.ActionType.SIDE_PREALLOCATIONS_SAVE

    def get_tables(self):
        # The workspace renders one shared, searchable matrix below its editor.
        return []

    def _prelim_rounds(self):
        return self.tournament.prelim_rounds()

    def get_selected_round(self):
        prelim_rounds = list(self._prelim_rounds())
        if not prelim_rounds:
            return None

        round_seq = self.request.GET.get("round_seq")
        if round_seq is None and self.request.method == "POST":
            round_seq = (
                self.request.POST.get("bye-selected_round") or
                self.request.POST.get("manual-selected_round") or
                self.request.POST.get("generate-target_round")
            )
        if round_seq:
            try:
                return next(round for round in prelim_rounds if str(round.seq) == str(round_seq) or str(round.id) == str(round_seq))
            except StopIteration:
                pass
        return next((r for r in prelim_rounds if r.draw_status == Round.Status.NONE), prelim_rounds[0])

    def get_generate_form(self):
        form = SideAllocationGenerateForm(
            self.tournament,
            selected_round=self.get_selected_round(),
            data=self.request.POST if self.request.method == "POST" and self.request.POST.get("action") == "generate" else None,
            prefix="generate",
        )
        targets = self._prelim_rounds().filter(draw_status=Round.Status.NONE)
        form.fields['target_round'].queryset = targets
        selected = self.get_selected_round()
        if not form.is_bound and selected and selected.draw_status != Round.Status.NONE:
            form.initial['target_round'] = targets.first()
        return form

    @staticmethod
    def _readonly_after_draw(form, round_):
        if round_.draw_status != Round.Status.NONE:
            for field in form.fields.values():
                field.disabled = True
        return form

    def get_bye_form(self, selected_round, team_groups=None):
        if selected_round is None:
            return None
        if team_groups is None:
            team_groups = get_round_team_groups(selected_round)
        return self._readonly_after_draw(SideAllocationByeOverrideForm(
            self.tournament,
            selected_round,
            active_teams=team_groups["active_teams"],
            data=self.request.POST if self.request.method == "POST" and self.request.POST.get("action") == "bye" else None,
            prefix="bye",
        ), selected_round)

    def get_manual_form(self, selected_round, team_groups=None):
        if selected_round is None:
            return None
        if team_groups is None:
            team_groups = get_round_team_groups(selected_round)
        return self._readonly_after_draw(SideAllocationManualForm(
            self.tournament,
            selected_round,
            teams=team_groups["active_teams"],
            data=self.request.POST if self.request.method == "POST" and self.request.POST.get("action") == "manual" else None,
            prefix="manual",
        ), selected_round)

    def get_allocation_rows(self, rounds, teams, selected_round=None, editable_team_ids=()):
        tsas = {}
        for tsa in TeamSideAllocation.objects.filter(round__in=rounds):
            tsas[(tsa.team_id, tsa.round_id)] = tsa.side
        bye_overrides = {
            (override.team_id, override.round_id)
            for override in ByeTeamOverride.objects.filter(round__in=rounds)
        }
        actual_sides = dict(((team_id, round_id), side) for team_id, round_id, side in DebateTeam.objects.filter(
            debate__round__in=rounds).values_list('team_id', 'debate__round_id', 'side'))

        rows = []
        for team in teams:
            cells = []
            for round in rounds:
                drawn = round.draw_status != Round.Status.NONE
                side = actual_sides.get((team.id, round.id)) if drawn else tsas.get((team.id, round.id))
                label = "?"
                if side == DebateSide.BYE or (not drawn and (team.id, round.id) in bye_overrides):
                    label = _("Bye")
                elif side is not None:
                    try:
                        label = get_side_name(self.tournament, side, "abbr")
                    except ValueError:
                        label = str(side)
                cells.append({"round": round, "label": label, "side": side,
                    "editable": not drawn and round == selected_round and team.id in editable_team_ids})
            rows.append({"team": team, "cells": cells})
        return rows

    def get_context_data(self, **kwargs):
        rounds = list(self._prelim_rounds())
        selected_round = self.get_selected_round()
        teams = list(self.tournament.team_set.order_by("short_name", "id"))
        team_groups = get_round_team_groups(selected_round) if selected_round is not None else None
        bye_form = kwargs.pop("bye_form", None) or self.get_bye_form(selected_round, team_groups=team_groups)
        manual_form = kwargs.pop("manual_form", None) or self.get_manual_form(selected_round, team_groups=team_groups)
        generate_form = kwargs.pop("generate_form", None) or self.get_generate_form()
        bye_override_team = get_bye_override_team(selected_round) if selected_round is not None else None

        if selected_round is None:
            summary = None
        else:
            summary = summarize_allocations(selected_round)
            summary["sides"] = [
                get_side_name(self.tournament, side, "full").capitalize()
                for side in self.tournament.sides
            ]
            summary["side_counts"] = [
                {
                    "value": side,
                    "label": get_side_name(self.tournament, side, "full").capitalize(),
                    "count": summary["counts"].get(side, 0),
                }
                for side in self.tournament.sides
            ]

        team_navigation = get_team_navigation(self.tournament, selected_round, teams)
        team_statistics = {team["id"]: team["statistics"] for team in team_navigation["teams"]}
        team_ranks = {team["id"]: team["rank"] for team in team_navigation["teams"]}
        manual_rows = []
        if manual_form is not None:
            for team in manual_form.teams:
                manual_rows.append({
                    "team": team, "field": manual_form[manual_form._field_name(team.id)],
                    "statistics": team_statistics[team.id], "rank": team_ranks[team.id],
                })

        kwargs.update({
            "editable_round": selected_round if selected_round and selected_round.draw_status == Round.Status.NONE else None,
            "target_round_choices": [r for r in rounds if r.draw_status == Round.Status.NONE],
            "source_round_choices": [r for r in rounds if r.draw_status in (
                Round.Status.CONFIRMED, Round.Status.TEAMS_RELEASED, Round.Status.RELEASED)],
            "bulk_apply_url": reverse_tournament('draw-side-allocations-bulk', self.tournament),
            "rounds": rounds,
            "round": selected_round or self.tournament.current_round,
            "selected_round": selected_round,
            "generate_form": generate_form,
            "bye_form": bye_form,
            "manual_form": manual_form,
            "allocation_rows": self.get_allocation_rows(rounds, teams, selected_round, {row['team'].id for row in manual_rows}),
            "matrix_side_choices": [(side, get_side_name(self.tournament, side, 'full').capitalize()) for side in self.tournament.sides],
            "team_navigation": team_navigation,
            "allocation_summary": summary,
            "manual_rows": manual_rows,
            "two_team_sides": len(self.tournament.sides) == 2,
            "bye_teams": [] if team_groups is None else team_groups["bye_teams"],
            "bye_override_team": bye_override_team,
            "side_allocation_mode": None if selected_round is None else get_effective_side_allocation_mode(selected_round),
            "active_teams": [] if team_groups is None else team_groups["active_teams"],
            "unavailable_teams": [] if team_groups is None else team_groups["unavailable_teams"],
            "draw_teams": [] if team_groups is None else team_groups["draw_teams"],
        })
        return super().get_context_data(**kwargs)

    def _lock_editable_round(self, round_):
        locked = self.tournament.prelim_rounds().select_for_update().get(pk=round_.pk)
        if locked.draw_status != Round.Status.NONE:
            messages.error(self.request, _("Can't change side pre-allocations after generating the draw."))
            return False
        return True

    def get_success_url(self, selected_round):
        url = reverse_tournament("draw-side-allocations", self.tournament)
        if selected_round is None:
            return url
        return add_query_string_parameter(url, "round_seq", selected_round.seq)

    def _add_allocation_summary_message(self, round):
        summary = summarize_allocations(round)
        mode = get_effective_side_allocation_mode(round)
        strict_preallocation = mode == "preallocated"

        if ((not strict_preallocation) or summary["missing"] == 0) and ((not strict_preallocation) or summary["balanced"]) and summary["extra_assigned"] == 0:
            return

        warning_bits = []
        if strict_preallocation and summary["missing"] > 0:
            warning_bits.append(ngettext(
                "%(count)d active team is unassigned.",
                "%(count)d active teams are unassigned.",
                summary["missing"],
            ) % {"count": summary["missing"]})
        if summary["extra_assigned"] > 0:
            warning_bits.append(ngettext(
                "%(count)d saved allocation belongs to a team that is currently unavailable.",
                "%(count)d saved allocations belong to teams that are currently unavailable.",
                summary["extra_assigned"],
            ) % {"count": summary["extra_assigned"]})
        if strict_preallocation and len(self.tournament.sides) == 2 and summary["missing"] == 0 and not summary["balanced"]:
            side_names = [get_side_name(self.tournament, side, "full").capitalize() for side in self.tournament.sides]
            counts = summary["counts"]
            warning_bits.append(_("Current split is %(left)s %(left_count)d / %(right)s %(right_count)d, which doesn't match a valid split for the active teams in this round.") % {
                "left": side_names[0],
                "left_count": counts.get(self.tournament.sides[0], 0),
                "right": side_names[1],
                "right_count": counts.get(self.tournament.sides[1], 0),
            })

        if warning_bits:
            messages.warning(self.request, " ".join(warning_bits) + " " + _(("Pre-allocated draws work best when every active team is "
                "assigned and the saved side split is valid for the current field.")))

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        selected_round = self.get_selected_round()

        if action == "generate":
            generate_form = self.get_generate_form()
            bye_form = self.get_bye_form(selected_round)
            manual_form = self.get_manual_form(selected_round)
            if not generate_form.is_valid():
                return self.render_to_response(self.get_context_data(generate_form=generate_form, bye_form=bye_form, manual_form=manual_form))

            target_round = generate_form.cleaned_data["target_round"]
            if not self._lock_editable_round(target_round):
                return HttpResponseRedirect(self.get_success_url(target_round))
            mode = generate_form.cleaned_data["mode"]
            try:
                if mode == SideAllocationGenerateForm.MODE_RANDOM:
                    generate_random_allocations(target_round)
                    messages.success(self.request, _("Random side allocations generated for %(round)s.") % {"round": target_round.name})
                elif mode == SideAllocationGenerateForm.MODE_OPPOSITE:
                    source_round = generate_form.cleaned_data["source_round"]
                    allocations = generate_opposite_allocations(target_round, source_round)
                    messages.success(self.request, _("Side allocations for %(target)s were copied as the opposite of %(source)s.") % {
                        "target": target_round.name,
                        "source": source_round.name,
                    })
                    assigned_sides = {side for side in allocations.values() if side is not None}
                    if len(allocations) >= 2 and len(assigned_sides) == 1:
                        messages.warning(self.request, _(("All teams in %(target)s were assigned the same side because %(source)s has one-sided side "
                            "allocations, so this round can't be paired. Balance the sides before pairing this round.")) % {
                            "target": target_round.name,
                            "source": source_round.name,
                        })
                elif mode == SideAllocationGenerateForm.MODE_ALL_AFF:
                    generate_all_affirmation_allocations(target_round)
                    messages.success(self.request, _("All teams set to affirmation for %(round)s.") % {"round": target_round.name})
                elif mode == SideAllocationGenerateForm.MODE_ALL_NEG:
                    generate_all_negation_allocations(target_round)
                    messages.success(self.request, _("All teams set to negation for %(round)s.") % {"round": target_round.name})
                else:
                    replace_round_allocations(target_round, {})
                    messages.success(self.request, _("Cleared saved side allocations for %(round)s. This round will pair first and assign sides afterwards.") % {
                        "round": target_round.name,
                    })
                self.log_action()
                self._add_allocation_summary_message(target_round)
                return HttpResponseRedirect(self.get_success_url(target_round))
            except SideAllocationError as e:
                transaction.set_rollback(True)
                messages.error(self.request, str(e))
                return self.render_to_response(self.get_context_data(generate_form=generate_form, bye_form=bye_form, manual_form=manual_form))

        if action == "bye":
            bye_form = self.get_bye_form(selected_round)
            generate_form = self.get_generate_form()
            manual_form = self.get_manual_form(selected_round)
            if not bye_form.is_valid():
                return self.render_to_response(self.get_context_data(generate_form=generate_form, bye_form=bye_form, manual_form=manual_form))

            target_round = bye_form.cleaned_data["selected_round"]
            if not self._lock_editable_round(target_round):
                return HttpResponseRedirect(self.get_success_url(target_round))
            team = bye_form.get_team()
            replace_bye_override(target_round, team)
            if team is None:
                messages.success(self.request, _("Cleared the bye override for %(round)s. The tournament setting will be used.") % {"round": target_round.name})
            else:
                messages.success(self.request, _("Set %(team)s as the manual bye override for %(round)s.") % {
                    "team": team.short_name,
                    "round": target_round.name,
                })
            self.log_action()
            self._add_allocation_summary_message(target_round)
            return HttpResponseRedirect(self.get_success_url(target_round))

        if action == "manual":
            manual_form = self.get_manual_form(selected_round)
            bye_form = self.get_bye_form(selected_round)
            generate_form = self.get_generate_form()
            if not manual_form.is_valid():
                return self.render_to_response(self.get_context_data(generate_form=generate_form, bye_form=bye_form, manual_form=manual_form))

            target_round = manual_form.cleaned_data["selected_round"]
            if not self._lock_editable_round(target_round):
                return HttpResponseRedirect(self.get_success_url(target_round))
            allocations = manual_form.get_allocations()
            replace_round_allocations(target_round, allocations)
            messages.success(self.request, _("Saved side allocations for %(round)s.") % {"round": target_round.name})
            self.log_action()
            self._add_allocation_summary_message(target_round)
            return HttpResponseRedirect(self.get_success_url(target_round))

        messages.error(self.request, _("Unrecognized side allocation action."))
        return HttpResponseRedirect(self.get_success_url(selected_round))


class SideAllocationMatrixView(AdministratorMixin, TournamentMixin, View):
    """Keep preview bookmarks pointing to the consolidated workspace."""
    view_permission = Permission.EDIT_ALLOCATESIDES

    def get(self, request, *args, **kwargs):
        url = reverse_tournament('draw-side-allocations', self.tournament)
        if request.GET.get('round_seq'):
            url = add_query_string_parameter(url, 'round_seq', request.GET['round_seq'])
        return HttpResponseRedirect(url)


class UpdateSidePreallocationView(AdministratorMixin, LogActionMixin, TournamentMixin, View):
    edit_permission = Permission.EDIT_ALLOCATESIDES
    action_log_type = ActionLogEntry.ActionType.SIDE_PREALLOCATIONS_SAVE

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        try:
            body = json.loads(request.body.decode('utf-8'))
            team = self.tournament.team_set.get(pk=body['team_id'])
            round_ = self.tournament.prelim_rounds().select_for_update().get(pk=body['round_id'])
        except (KeyError, TypeError, ValueError, Team.DoesNotExist, Round.DoesNotExist):
            return JsonResponse({'status': 'false', 'message': _("Invalid team or round.")}, status=400)

        if round_.draw_status != Round.Status.NONE:
            message = _("Can't change a side pre-allocation once the draw for "
                        "that round has been generated.")
            return JsonResponse({'status': 'false', 'message': message}, status=400)

        side = body.get('side')
        if side is None:
            TeamSideAllocation.objects.filter(round=round_, team=team).delete()
        elif type(side) is not int or side not in self.tournament.sides:
            return JsonResponse({'status': 'false', 'message': _("Invalid side.")}, status=400)
        else:
            TeamSideAllocation.objects.update_or_create(
                round=round_, team=team, defaults={'side': side})

        self.log_action()
        summary = summarize_allocations(round_)
        return JsonResponse({'status': 'true', 'summary': {
            'assigned': summary['assigned'], 'missing': summary['missing'], 'counts': summary['counts'],
        }})


class BulkApplySidePreallocationView(AdministratorMixin, LogActionMixin, TournamentMixin, PostOnlyRedirectView):
    edit_permission = Permission.EDIT_ALLOCATESIDES
    action_log_type = ActionLogEntry.ActionType.SIDE_PREALLOCATIONS_SAVE
    tournament_redirect_pattern_name = 'draw-side-allocations'

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        try:
            target_round = self.tournament.prelim_rounds().select_for_update().get(pk=request.POST.get('target_round_id'))
            source_round = self.tournament.prelim_rounds().get(pk=request.POST.get('source_round_id'))
        except (TypeError, ValueError, Round.DoesNotExist):
            messages.error(request, _("Invalid round."))
            return super().post(request, *args, **kwargs)

        if request.POST.get('direction') not in ('same', 'opposite') or source_round.seq >= target_round.seq:
            messages.error(request, _("Choose an earlier source round and a valid copy direction."))
            return super().post(request, *args, **kwargs)
        invert = request.POST.get('direction') == 'opposite'

        if target_round.draw_status != Round.Status.NONE:
            messages.error(request, _("Can't set side pre-allocations for a round whose draw "
                        "has already been generated."))
            return super().post(request, *args, **kwargs)
        if source_round.draw_status not in (Round.Status.CONFIRMED, Round.Status.TEAMS_RELEASED, Round.Status.RELEASED):
            messages.error(request, _("The source round must be a finished round with a confirmed draw."))
            return super().post(request, *args, **kwargs)

        if invert and len(self.tournament.sides) == 2:
            try:
                generate_opposite_allocations(target_round, source_round)
            except SideAllocationError as error:
                transaction.set_rollback(True)
                messages.error(request, str(error))
                return super().post(request, *args, **kwargs)
            self.log_action()
            messages.success(request, _("Side allocations generated from the opposite sides of the source round."))
            return super().post(request, *args, **kwargs)

        teams_in_debate = len(self.tournament.sides)
        actual_sides = dict(DebateTeam.objects.filter(
            debate__round=source_round).values_list('team_id', 'side'))

        applied = 0
        skipped = 0
        for team in self.tournament.team_set.all():
            side = actual_sides.get(team.id)
            if side is None or side == DebateSide.BYE:
                skipped += 1
                continue
            new_side = opposite_side(side, teams_in_debate) if invert else side
            TeamSideAllocation.objects.update_or_create(
                round=target_round, team=team, defaults={'side': new_side})
            applied += 1

        self.log_action()
        messages.success(request, ngettext(
            "Set the side pre-allocation for %(applied)d team (skipped %(skipped)d with no result in %(round)s).",
            "Set the side pre-allocation for %(applied)d teams (skipped %(skipped)d with no result in %(round)s).",
            applied,
        ) % {'applied': applied, 'skipped': skipped, 'round': source_round.name})
        return super().post(request, *args, **kwargs)


class PublicSideAllocationsView(PublicTournamentPageMixin, BaseSideAllocationsView):
    public_page_preference = 'public_side_allocations'


class EditDebateTeamsView(DebateDragAndDropMixin, AdministratorMixin, TemplateView):
    template_name = "edit_debate_teams.html"
    page_title = gettext_lazy("Edit Matchups")
    prefetch_teams = False # Fetched in full as get_serialised
    edit_permission = Permission.EDIT_DEBATETEAMS

    def _get_team_histories_map(self):
        now_seq = self.round.seq
        histories = {}
        debates = Debate.objects.filter(
            round__tournament=self.tournament,
            round__seq__lt=now_seq,
        ).select_related('round').prefetch_related('debateteam_set')

        for debate in debates:
            team_ids = [dt.team_id for dt in debate.debateteam_set.all()]
            if len(team_ids) < 2:
                continue
            ago = now_seq - debate.round.seq
            for a, b in combinations(team_ids, 2):
                histories.setdefault(a, {'team': []})['team'].append({'id': b, 'ago': ago})
                histories.setdefault(b, {'team': []})['team'].append({'id': a, 'ago': ago})
        return histories

    def get_extra_info(self):
        info = super().get_extra_info()
        teams = Team.objects.filter(tournament=self.tournament).only('id', 'institution_id')
        team_institution_clashes = {}
        for t in teams:
            if t.institution_id:
                team_institution_clashes[t.id] = {'institution': [{'id': t.institution_id}]}
        team_histories = self._get_team_histories_map()
        info['clashes'] = {'teams': team_institution_clashes, 'adjudicators': {}}
        info['histories'] = {'teams': team_histories, 'adjudicators': {}}
        return info

    def get_serialised_allocatable_items(self):
        # TODO: account for shared teams
        teams = Team.objects.filter(tournament=self.tournament).prefetch_related('speaker_set', 'break_categories')
        teams = annotate_availability(teams, self.round)
        populate_win_counts(teams, for_draw=True)
        serialized_teams = EditDebateTeamsTeamSerializer(teams, many=True)
        return self.json_render(serialized_teams.data)

    def debates_or_panels_factory(self, debates):
        return EditDebateTeamsDebateSerializer(
            debates, many=True, context={'sides': self.tournament.sides})
