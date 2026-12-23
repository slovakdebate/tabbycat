"""JSON versions of the private-URL ballot pages, for the Compass app.

These subclass the ordinary private-URL views and only change how the response
is written, so validation, saving, logging and merging stay in one place. As on
those pages, the URL key is the only credential.
"""

import re
from html import unescape

from django.db.models import Q
from django.http import Http404, JsonResponse
from django.utils.decorators import method_decorator
from django.utils.html import strip_tags
from django.utils.timezone import localtime
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View

from adjallocation.allocation import AdjudicatorAllocation
from adjallocation.models import DebateAdjudicator
from adjfeedback.forms import make_feedback_form_class
from adjfeedback.models import AdjudicatorFeedback
from draw.models import Debate
from draw.types import DebateSide
from options.utils import use_team_code_names, use_team_code_names_data_entry
from participants.models import Adjudicator
from participants.templatetags.team_name_for_data_entry import team_name_for_data_entry
from tournaments.mixins import PersonalizablePublicTournamentPageMixin, SingleObjectByRandomisedUrlMixin
from tournaments.models import Round
from tournaments.utils import get_side_name

from .forms import BallotTextFeedbackForm
from .models import BallotSubmission
from .views import (AdjudicatorPrivateUrlBallotScoresheetView, ballot_text_feedback_for_ballot,
                    BaseBallotSetView, OldPublicNewBallotSetByRandomisedUrlView)


def team_name(team, config):
    name = team_name_for_data_entry(team, config)
    return strip_tags(name) if config == 'both' else name


def debate_info(debate, use_codes):
    return {
        'id': debate.id,
        'round': debate.round.name,
        'round_seq': debate.round.seq,
        'room': debate.venue.display_name if debate.venue else "",
        'teams': [team_name(dt.team, use_codes) for dt in sorted(debate.debateteam_set.all(), key=lambda dt: dt.side)],
    }


def side_names(tournament, sides, confirmed):
    return [get_side_name(tournament, side, 'full').capitalize() if confirmed else _("Team %(num)d") % {'num': i}
        for i, side in enumerate(sides, start=1)]


ROLES = {
    DebateAdjudicator.TYPE_CHAIR: 'chair',
    DebateAdjudicator.TYPE_PANEL: 'panellist',
    DebateAdjudicator.TYPE_TRAINEE: 'trainee',
}


def serialize_adjudicator(adj, tournament, chair, trainee):
    # Redacted names are HTML.
    return {'name': strip_tags(adj.get_public_name(tournament)), 'chair': chair, 'trainee': trainee}


def plain_info_slide(text):
    """Compass escapes HTML, and Motion.info_slide_plain would give it Markdown."""
    if not text.startswith('<p'):
        return text
    text = re.sub(r'\s+', ' ', text)
    text = re.sub(r'<li\b[^>]*>', '• ', text)
    text = re.sub(r'<br\b[^>]*>|</(?:li|tr)>', '\n', text)
    text = re.sub(r'</(?:p|ul|ol|h\d|div|blockquote|table)>', '\n\n', text)
    lines = (line.strip() for line in unescape(strip_tags(text)).split('\n'))
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def serialize_round(round, current):
    data = {
        'name': round.name,
        'seq': round.seq,
        'current': current,
        'draw_released': round.draw_released_for_public,
        'adjudicators_released': round.draw_status == Round.Status.RELEASED,
    }
    if current:
        data['starts_at'] = localtime(round.starts_at).strftime('%H:%M') if round.starts_at else None
        # Judges are told once motions are released, so this doesn't depend on the public motions page.
        data['motions'] = [
            {'text': rm.motion.text, 'info_slide': plain_info_slide(rm.motion.info_slide)}
            for rm in round.roundmotion_set.order_by('seq').select_related('motion')
        ] if round.motions_released else None
    return data


def serialize_field(bound_field, label=None):
    if bound_field is None:
        return None
    field = bound_field.field
    attrs = field.widget.attrs
    value = bound_field.value()
    data = {
        'name': bound_field.html_name,
        'label': str(label or bound_field.label),
        'type': field.widget.input_type,
        'readonly': bool(attrs.get('readonly')),
    }
    if data['type'] == 'checkbox':
        data['value'] = bool(field.to_python(value))
        return data
    data['value'] = "" if value is None else str(value)
    if data['type'] == 'select':
        data['choices'] = [["" if key is None else str(key), str(text)] for key, text in field.choices]
    elif data['type'] == 'number':
        data.update({key: str(attrs[key]) for key in ('min', 'max', 'step', 'weight') if key in attrs})
        # Criteria are checked in clean(), so the field itself is never required.
        data['optional'] = attrs.get('data-required') == 'false'
    return data


def serialize_row(row, first_sheet):
    if row.get('is_cross_group'):
        return {
            'name': str(row['name']),
            'parts': [serialize_field(cross['field'], cross['name']) for cross in row['crosses']],
            'total': serialize_field(row['total'], row['name']),
        }
    return {
        'name': str(row['name']),
        # Every sheet shares the same speakers, so they're only chosen once.
        'speaker': serialize_field(row['speaker'], row['name']) if first_sheet else None,
        'ghost': serialize_field(row['ghost']) if first_sheet else None,
        'parts': [serialize_field(field, criterion.name) for criterion, field in row['criteria']],
        'total': serialize_field(row['score'], row['name']),
    }


def serialize_form(form):
    """Describes a ballot form's fields, grouped as they are on the page."""
    supported = form.has_scores and not form.choosing_sides and not form.using_speaker_ranks and len(form.sides) <= 2
    if not supported:
        return {'supported': False}

    sheets = []
    for i, sheet in enumerate(form.scoresheets()):
        first = i == 0
        sheets.append({
            'adjudicator': sheet['adjudicator'].get_public_name(form.tournament) if sheet.get('adjudicator') else "",
            'teams': [{
                'side': team['side_code'],
                'side_name': str(team['side_name']),
                'name': team_name(team['team'], form.use_codes),
                'forfeit': serialize_field(team['forfeit'], _("Forfeit")) if first else None,
                'rows': [serialize_row(row, first) for row in team['speakers']],
            } for team in sheet['teams']],
            'winner': serialize_field(sheet.get('declared_winner')),
            'self_split': serialize_field(sheet.get('self_split')) if first else None,
        })
    return {
        'supported': True,
        'motion': serialize_field(form['motion'], _("Motion")) if form.using_motions else None,
        'vetoes': [serialize_field(field) for field in form.motion_veto_fields()] if form.using_vetoes else [],
        'password': serialize_field(form['password']) if form.has_tournament_password else None,
        'sheets': sheets,
    }


def feedback_progress(adjudicator, tournament):
    """How many judges the adjudicator may give feedback on in each debate, and how
    many of those they already have. The feedback form itself decides who's allowed."""
    if tournament.pref('participant_feedback') != 'private-urls':
        return {}
    done = set(AdjudicatorFeedback.objects.filter(
        source_adjudicator__adjudicator=adjudicator, confirmed=True,
    ).values_list('source_adjudicator__debate_id', 'adjudicator_id'))
    progress = {}
    form_class = make_feedback_form_class(adjudicator, tournament, {})
    for _round, targets in form_class.base_fields['target'].choices[1:]:
        for value, _name in targets:
            debate_id, target_id = map(int, value.split('-'))
            counts = progress.setdefault(debate_id, {'targets': 0, 'submitted': 0})
            counts['targets'] += 1
            counts['submitted'] += (debate_id, target_id) in done
    return progress


def error_response(message, status):
    return JsonResponse({'error': str(message)}, status=status)


@method_decorator([csrf_exempt, never_cache], name='dispatch')
class CompassJsonMixin:

    not_found_message = gettext_lazy("Ballot not found.")

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except Http404:
            # An HTML 404 tells Compass that this server lacks these endpoints.
            return error_response(self.not_found_message, 404)

    def render_page_disabled_error_page(self):
        return error_response(_("Ballots can't be entered with private URLs in this tournament."), 403)


class CompassDebatesView(CompassJsonMixin, SingleObjectByRandomisedUrlMixin, PersonalizablePublicTournamentPageMixin, View):
    """Lists an adjudicator's released debates, latest round first."""

    model = Adjudicator
    allow_null_tournament = True

    def is_page_enabled(self, tournament):
        return True

    def get(self, request, *args, **kwargs):
        adjudicator = self.get_object()
        t = self.tournament
        debateadjs = DebateAdjudicator.objects.filter(
            adjudicator=adjudicator,
            debate__round__tournament=t,
            debate__round__draw_status=Round.Status.RELEASED,
        ).exclude(
            debate__debateteam__side=DebateSide.BYE,
        ).select_related('debate__round', 'debate__venue').prefetch_related(
            'debate__debateteam_set__team', 'debate__debateadjudicator_set__adjudicator',
            'debate__venue__venuecategory_set',
        ).order_by('-debate__round__seq', 'debate_id')
        if t.pref('solo_speech_format') and t.pref('teams_in_debate') == 1:
            debateadjs = debateadjs.filter(type=DebateAdjudicator.TYPE_CHAIR)
        debates = [da.debate for da in debateadjs]
        roles = {da.debate_id: ROLES[da.type] for da in debateadjs}

        ballots = BallotSubmission.objects.filter(debate__in=debates, discarded=False)
        own = list(ballots.filter(participant_submitter=adjudicator).values_list('debate_id', flat=True))
        # Same visibility rule as AdjudicatorPrivateUrlBallotScoresheetView.
        if t.pref('individual_ballots'):
            ballots = ballots.filter(Q(participant_submitter=adjudicator) | Q(participant_submitter__isnull=True) | Q(confirmed=True))
        viewable = set(ballots.values_list('debate_id', flat=True))

        use_codes = use_team_code_names_data_entry(t, False)
        feedback = feedback_progress(adjudicator, t)
        current_rounds = t.current_rounds
        return JsonResponse({
            'name': adjudicator.name,  # each debate's panel lists only the others
            'can_submit': t.pref('participant_ballots') == 'private-urls',
            'show_draw': t.pref('public_draw') != 'off',
            # A motion can be released before its draw.
            'rounds': [
                serialize_round(r, r in current_rounds) for r in t.round_set.order_by('-seq')
                if r.draw_released_for_public or (r in current_rounds and r.motions_released)
            ],
            'debates': [{
                **debate_info(debate, use_codes),
                # In the order of the teams.
                'sides': side_names(t, sorted(dt.side for dt in debate.debateteam_set.all()), debate.sides_confirmed),
                'role': roles[debate.id],
                'panel': [
                    serialize_adjudicator(adj, t, type == DebateAdjudicator.TYPE_CHAIR, type == DebateAdjudicator.TYPE_TRAINEE)
                    for adj, type in debate.adjudicators.with_debateadj_types() if adj != adjudicator
                ],
                'submissions': own.count(debate.id),
                'viewable': debate.id in viewable,
                'feedback': feedback.get(debate.id),
            } for debate in debates],
        })


class CompassDrawView(CompassJsonMixin, SingleObjectByRandomisedUrlMixin, PersonalizablePublicTournamentPageMixin, View):
    """A released round's draw, showing only what the public draw page would.
    Earlier rounds stay available even if only the current one has a public page."""

    model = Adjudicator
    allow_null_tournament = True

    def is_page_enabled(self, tournament):
        return tournament.pref('public_draw') != 'off'

    def render_page_disabled_error_page(self):
        return error_response(_("The draw isn't public in this tournament."), 403)

    def serialize_debate(self, debate, adjudicator, released):
        t = self.tournament
        # Not debate_info(), whose team names are for whoever enters the ballot.
        use_codes = 'code' if use_team_code_names(t, admin=False) else 'off'
        allocation = list(debate.adjudicators.with_positions()) if released else []
        teams = {dt.side: team_name(dt.team, use_codes) for dt in debate.debateteam_set.all()}
        return {
            'id': debate.id,
            'room': debate.venue.display_name if debate.venue else "",
            # One per side, in the order of the round's side names; a bye has just the one team.
            'teams': list(teams.values()) if debate.is_bye else [teams.get(side, "") for side in t.sides],
            'bye': debate.is_bye,
            'adjudicators': [
                serialize_adjudicator(adj, t, position == AdjudicatorAllocation.POSITION_CHAIR,
                    position == AdjudicatorAllocation.POSITION_TRAINEE)
                for adj, position in allocation
            ],
            'mine': any(adj == adjudicator for adj, _position in allocation),
        }

    def get(self, request, *args, **kwargs):
        adjudicator = self.get_object()
        round = self.tournament.round_set.filter(seq=kwargs['round_seq']).first()
        if round is None or not round.draw_released_for_public:
            return error_response(_("The draw for this round hasn't been released."), 404)

        released = round.draw_status == Round.Status.RELEASED
        debate_set = list(round.debate_set_with_prefetches(speakers=False))
        sides_confirmed = all(debate.sides_confirmed for debate in debate_set)
        debates = [self.serialize_debate(debate, adjudicator, released) for debate in debate_set]
        debates.sort(key=lambda debate: debate['bye'])
        return JsonResponse({
            'name': round.name,
            'adjudicators_released': released,
            'sides': side_names(self.tournament, self.tournament.sides, sides_confirmed),
            'debates': debates,
        })


class CompassBallotEntryView(CompassJsonMixin, OldPublicNewBallotSetByRandomisedUrlView):
    """Describes the ballot form on GET, and submits it on POST."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if 'data' in kwargs:
            # Adjudicators submit drafts; confirming is for the tab room.
            data = kwargs['data'].copy()
            data['debate_result_status'] = Debate.STATUS_DRAFT
            data.pop('confirmed', None)
            data.pop('discarded', None)
            kwargs['data'] = data
        return kwargs

    def add_success_message(self):
        pass

    def error_page(self, message):
        return error_response(message, 409)

    def render_to_response(self, context, **response_kwargs):
        return JsonResponse({
            'debate': debate_info(self.debate, context['form'].use_codes),
            'prefilled': self.prefilled,
            'previous_submissions': len(context['all_ballotsubs']),
            # Lets Compass check whether a ballot arrived after a dropped connection.
            'own_submissions': self.debate.ballotsubmission_set.filter(
                discarded=False, participant_submitter=self.object).count(),
            **serialize_form(context['form']),
        })

    def form_invalid(self, form):
        return JsonResponse({'errors': form.errors}, status=422)

    def form_valid(self, form):
        super().form_valid(form)
        return JsonResponse({'ok': True}, status=201)


class CompassBallotView(CompassJsonMixin, AdjudicatorPrivateUrlBallotScoresheetView):
    """Shows a submitted ballot on GET, and saves its notes on POST."""

    def response_error(self, error):
        status, message = error
        return error_response(message, status)

    def render_to_response(self, context, **response_kwargs):
        ballot = self._get_visible_ballot()
        editable = self._get_editable_ballot()
        self.debate, self.ballotsub = self.object, ballot
        form = BaseBallotSetView.get_form_class(self)(ballotsub=ballot, tabroom=False)
        feedback = ballot_text_feedback_for_ballot(editable) if editable else None
        data = serialize_form(form)
        if ballot.forfeit and data['supported']:
            # Forfeits are saved with made-up scores, so the form can't tell who forfeited.
            losers = set(ballot.teamscore_set.filter(win=False).values_list('debate_team__side', flat=True))
            for team in data['sheets'][0]['teams']:
                if team['forfeit']:
                    team['forfeit']['value'] = team['side'] in losers
        return JsonResponse({
            'debate': debate_info(self.object, form.use_codes),
            'confirmed': ballot.confirmed,
            'can_edit_notes': editable is not None,
            'notes': feedback.text if feedback else "",
            **data,
        })

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if error := self.check_permissions():
            return self.response_error(error)
        ballot = self._get_editable_ballot()
        if ballot is None:
            return error_response(_("Notes can only be added after submitting your own ballot."), 409)
        form = BallotTextFeedbackForm(request.POST)
        if not form.is_valid():
            return JsonResponse({'errors': form.errors}, status=422)
        form.save(ballot, adjudicator=self._get_adjudicator(), user=request.user)
        return JsonResponse({'ok': True})
