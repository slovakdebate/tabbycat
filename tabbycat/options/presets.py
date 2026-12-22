import logging
from copy import copy
from decimal import Decimal
from typing import Any, Callable, NamedTuple

from django import forms
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from .forms import tournament_preference_form_builder, TournamentPreferenceForm

logger = logging.getLogger(__name__)


class PresetApplyAction(NamedTuple):
    """Labelled side effect run when a preset is applied (not stored as a preference)."""

    id: str
    label: Any
    apply: Callable[[Any], None]
    default_enabled: bool = True
    would_change: Callable[[Any], bool] | None = None

    def is_changed_for_tournament(self, tournament: Any) -> bool:
        if self.would_change is not None:
            return self.would_change(tournament)
        return True


def _all_subclasses(cls):
    for subclass in cls.__subclasses__():
        yield from _all_subclasses(subclass)
        yield subclass


def all_presets():
    yield from _all_subclasses(PreferencesPreset)


def presets_for_form():
    presets = all_presets()
    choices = []
    for index, preset in enumerate(presets):
        if preset.show_in_list:
            choices.append((preset.name, preset.name))

    choices.sort(key=lambda x: x[1]) # Sort by name
    return choices


public_presets_for_form = [
    (True, _('Enable Public Information')),
    (False, _('Disable Public Information')),
]


data_entry_presets_for_form = [
    (False, _('Disabled (tab staff only)')),
    ("private-urls", _('Use private URLs')),
    ("public", _('Use publicly accessible form')),
]


def get_preset_from_slug(slug):
    selected_presets = [x for x in all_presets() if slugify(x.__name__) == slug]
    if len(selected_presets) == 0:
        raise ValueError("Preset {!r} not found.".format(slug))
    elif len(selected_presets) > 1:
        logger.warning("Found more than one preset for %s", slug)
    return selected_presets[0]


class PreferencesPreset:
    show_in_list                               = False
    apply_actions                              = ()

    @classmethod
    def get_preferences(cls):
        for key in dir(cls):
            if '__' in key and not key.startswith('__'):
                yield key

    @classmethod
    def get_apply_actions(cls):
        return cls.apply_actions

    @classmethod
    def _run_apply_actions(cls, tournament, selected_action_ids):
        """selected_action_ids None: run each action where default_enabled (CLI / configure).
        Otherwise run only ids present in the set (preset form checkboxes)."""
        for action in cls.get_apply_actions():
            if selected_action_ids is None:
                if not action.default_enabled:
                    continue
            elif action.id not in selected_action_ids:
                continue
            logger.info("Applying preset action %s for tournament %s", action.id, tournament.slug)
            action.apply(tournament)

    @classmethod
    def get_form(cls, tournament, **kwargs):
        pref_tuples = [tuple(key.split('__', 1)[::-1]) for key in cls.get_preferences()]
        BaseForm = tournament_preference_form_builder(tournament, pref_tuples)  # noqa: N806
        action_specs = list(cls.get_apply_actions())
        if action_specs:

            def update_preferences(self, **kwargs):
                # Not a normal class-body method: zero-arg super() is invalid here.
                TournamentPreferenceForm.update_preferences(self, **kwargs)
                inst = self.manager.instance
                selected = {a.id for a in action_specs if self.cleaned_data.get(f'preset_action__{a.id}')}
                cls._run_apply_actions(inst, selected)

            attrs = {
                'update_preferences': update_preferences,
            }
            for a in action_specs:
                attrs[f'preset_action__{a.id}'] = forms.BooleanField(
                    label=a.label,
                    required=False,
                    initial=a.default_enabled,
                    widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
                )
            FormClass = type('PresetFormWithApplyActions', (BaseForm,), attrs)  # noqa: N806
            form = FormClass(**kwargs)
            form.preset_action_rows = tuple((a, form[f'preset_action__{a.id}']) for a in action_specs)
        else:
            form = BaseForm(**kwargs)
            form.preset_action_rows = ()

        actions_by_id = {a.id: a for a in action_specs}
        for field in form:
            if field.name.startswith('preset_action__'):
                aid = field.name[len('preset_action__'):]
                spec = actions_by_id.get(aid)
                field.changed = spec.is_changed_for_tournament(tournament) if spec else True
                continue
            # Copying required to avoid blanks added to list fields
            field.initial = copy(getattr(cls, field.name))
            field.changed = tournament.preferences[field.name] != getattr(cls, field.name)

        if action_specs:
            pending_rows, already_rows = [], []
            for a in action_specs:
                bf = form[f'preset_action__{a.id}']
                if bf.changed:
                    pending_rows.append((a, bf))
                else:
                    already_rows.append((a, bf))
            form.preset_action_rows_pending = tuple(pending_rows)
            form.preset_action_rows_already = tuple(already_rows)
        else:
            form.preset_action_rows_pending = ()
            form.preset_action_rows_already = ()

        return form

    @classmethod
    def save(cls, tournament):
        for pref in cls.get_preferences():
            logger.info(f"Setting {pref} to {getattr(cls, pref)}")
            tournament.preferences[pref] = getattr(cls, pref)
        cls._run_apply_actions(tournament, None)

    @classmethod
    def configure_feedback_questions(cls, tournament):
        pass


class AustralsPreferences(PreferencesPreset):
    name         = _("Australs Rules")
    description  = _("3 vs 3 with replies, chosen motions, intermediate brackets, "
        "one-up-one-down. Compliant with AIDA rules.")
    show_in_list = True

    # Scoring
    scoring__score_min                         = Decimal('70') # Technically the speaks
    scoring__score_max                         = Decimal('80') # range is at the adj
    scoring__score_step                        = Decimal('1')  # core's discretion (it's
    scoring__reply_score_min                   = Decimal('35.0') # not in the constitution)
    scoring__reply_score_max                   = Decimal('40.0')
    scoring__reply_score_step                  = Decimal('0.5')
    scoring__maximum_margin                    = 0.0  # Rob Confirmed
    # Draws
    draw_rules__avoid_same_institution         = True
    draw_rules__avoid_team_history             = True
    draw_rules__draw_odd_bracket               = 'intermediate_bubble_up_down'
    draw_rules__draw_side_allocations          = 'balance'
    draw_rules__draw_pairing_method            = 'slide'
    draw_rules__draw_avoid_conflicts           = 'one_up_one_down'
    # Debate Rules
    debate_rules__teams_in_debate              = 2
    debate_rules__ballots_per_debate_prelim    = 'per-adj'
    debate_rules__ballots_per_debate_elim      = 'per-adj'
    debate_rules__substantive_speakers         = 3
    debate_rules__reply_scores_enabled         = True
    debate_rules__side_names                   = 'aff-neg'
    motions__motion_vetoes_enabled             = True
    motions__enable_motions                    = True
    # Standings Rules
    standings__standings_missed_debates        = 2  # TODO= check this
    standings__team_standings_precedence       = ['wins', 'speaks_sum']
    standings__speaker_standings_precedence    = ['average'] # constitutional
    standings__speaker_standings_extra_metrics = ['stdev', 'count']
    # UI Options
    ui_options__show_team_institutions         = False
    ui_options__show_adjudicator_institutions  = True


class BritishParliamentaryPreferences(PreferencesPreset):
    name         = _("British Parliamentary Rules")
    description  = _("2 vs 2 vs 2 vs 2. Compliant with WUDC rules.")
    show_in_list = True

    # WUDC Constitution: https://docs.google.com/document/d/19Hk8imODwOIr6zLCUUwqpAhSamoSqmL0ZdoeemY_XD0/edit?tab=t.0
    scoring__score_min                         = Decimal('50')
    scoring__score_max                         = Decimal('100') # WUDC Schedule 1: 5.3
    scoring__score_step                        = Decimal('1')
    scoring__maximum_margin                    = 0.0
    scoring__iron_person_behaviour             = 'count'  # WUDC 35.9.3.2
    # Debate Rules
    debate_rules__substantive_speakers         = 2
    debate_rules__teams_in_debate              = 4
    debate_rules__ballots_per_debate_prelim    = 'per-debate'
    debate_rules__ballots_per_debate_elim      = 'per-debate'
    debate_rules__speakers_in_ballots          = 'prelim'
    debate_rules__side_names                   = 'gov-opp'
    debate_rules__reply_scores_enabled         = False
    debate_rules__preparation_time             = 15
    motions__motion_vetoes_enabled             = False
    motions__enable_motions                    = False
    # Draw Rules
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = False
    draw_rules__bp_pullup_distribution         = 'anywhere'
    draw_rules__bp_position_cost               = 'entropy'
    draw_rules__bp_renyi_order                 = 1.0
    draw_rules__bp_position_cost_exponent      = 4.0
    draw_rules__bp_assignment_method           = 'hungarian_preshuffled'
    draw_rules__draw_pullup_penalty            = 100000
    # Standings Rules
    standings__standings_missed_debates        = -1 # Speakers always show
    standings__team_standings_precedence       = ['points', 'speaks_sum', 'firsts', 'seconds', 'draw_strength']
    standings__speaker_standings_precedence    = ['total'] # constitutional
    standings__speaker_standings_extra_metrics = ['average', 'stdev']
    # Feedback Rules
    feedback__adj_max_score                    = 10.0
    # UI Options
    ui_options__show_team_institutions         = False
    ui_options__show_adjudicator_institutions  = True
    # Email Sending - replace "wins" by "points"
    team_points_email_subject                  = "{{ TEAM }}'s current points after {{ ROUND }}: {{ POINTS }}"
    team_points_email_message                  = ("<p>Hi {{ USER }},</p>",
        "<p>Your team ({{ TEAM }}) currently has <strong>{{ POINTS }}</strong> points in the {{ TOURN }}.",
        "<p>Current Standings: {{ URL }}</p>")


class CanadianParliamentaryPreferences(PreferencesPreset):
    name         = _("Canadian Parliamentary Rules")
    show_in_list = True
    description  = _("2 vs 2 with replies (unscored) and POIs. May require "
        "additional configuration depending on regional variations.")
    # Scoring
    scoring__score_min                         = Decimal('50')
    scoring__score_max                         = Decimal('100')
    # Debate Rules
    debate_rules__reply_scores_enabled         = False # Not scored
    debate_rules__substantive_speakers         = 2
    debate_rules__side_names                   = 'gov-opp'
    debate_rules__ballots_per_debate_prelim    = 'per-debate'
    debate_rules__ballots_per_debate_elim      = 'per-debate'
    motions__motion_vetoes_enabled             = False
    motions__enable_motions                    = False
    # Draws
    draw_rules__avoid_same_institution         = False # TBC
    draw_rules__avoid_team_history             = False # TBC
    draw_rules__draw_odd_bracket               = 'pullup_top' # TBC
    draw_rules__draw_side_allocations          = 'balance'
    draw_rules__draw_pairing_method            = 'fold' # TBC
    draw_rules__draw_avoid_conflicts           = 'off'


class AustralianEastersPreferences(AustralsPreferences):
    name         = _("Australian Easters Rules")
    show_in_list = True
    description  = _("3 vs 3 without replies, set motions, novices, intermediate "
        "bubbles, one-up-one-down. Compliant with AIDA rules.")

    # Scoring
    scoring__score_min                         = Decimal('70')
    scoring__score_max                         = Decimal('80')
    scoring__maximum_margin                    = 15.0
    # Debate Rules
    debate_rules__reply_scores_enabled         = False
    motions__motion_vetoes_enabled             = True
    motions__enable_motions                    = True
    debate_rules__ballots_per_debate_prelim    = 'per-debate'
    debate_rules__ballots_per_debate_elim      = 'per-adj'
    # Standings Rules
    standings__speaker_standings_precedence    = ['average']  # constitutional


class NZEastersPreferences(AustralsPreferences):
    name         = _("2 vs 2 Impromptu")
    show_in_list = True
    description  = _("2 vs 2 with replies, chosen motions, chosen sides, and "
        "novice statuses.")

    # Scoring
    scoring__score_min                         = Decimal('60')
    scoring__score_max                         = Decimal('80')
    scoring__reply_score_min                   = Decimal('30.0')
    scoring__reply_score_max                   = Decimal('40.0')
    # Debate Rules
    debate_rules__reply_scores_enabled         = True
    motions__motion_vetoes_enabled             = True
    motions__enable_motions                    = True
    debate_rules__substantive_speakers         = 2
    # Standings
    standings__team_standings_precedence       = ['wins', 'wbw', 'speaks_sum', 'wbw', 'draw_strength', 'wbw']
    # Draw Rules
    draw_rules__draw_side_allocations          = 'manual-ballot'
    draw_rules__draw_odd_bracket               = 'intermediate'
    draw_rules__draw_pairing_method            = 'fold'
    draw_rules__draw_avoid_conflicts           = 'off'
    draw_rules__avoid_same_institution         = False # TODO: CHECK
    draw_rules__avoid_team_history             = False # TODO: CHECK


class JoyntPreferences(AustralsPreferences):
    name         = _("3 vs 3 Prepared")
    show_in_list = True
    description  = _("3 vs 3 with preallocated sides, publicly displayed sides "
        "and motions, and novice statuses.")

    # Scoring
    scoring__score_min                         = Decimal('60')
    scoring__score_max                         = Decimal('80')
    scoring__reply_score_min                   = Decimal('30.0')
    scoring__reply_score_max                   = Decimal('40.0')
    # Debate Rules
    debate_rules__reply_scores_enabled         = True
    motions__motion_vetoes_enabled             = False
    motions__enable_motions                    = False
    debate_rules__substantive_speakers         = 3
    # Draw Rules
    draw_rules__draw_side_allocations          = 'preallocated'
    draw_rules__draw_odd_bracket               = 'intermediate2'
    draw_rules__draw_pairing_method            = 'fold'
    draw_rules__draw_avoid_conflicts           = 'off'
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = False
    # Standings
    standings__team_standings_precedence       = ['wins', 'wbw', 'speaks_sum', 'wbw', 'draw_strength', 'wbw']
    # Public Features
    public_features__public_side_allocations   = True


class UADCPreferences(AustralsPreferences):
    name         = _("UADC Rules")
    show_in_list = True
    description  = _("3 vs 3 with replies, chosen motions, and all adjudicators "
        "can receive feedback from teams.")

    # Rules source = https://docs.google.com/document/d/1yoRcSR3mufyzOTxbOTxnGvdfxS-ODscVPN3CzzoD3mQ/edit?tab=t.0#heading=h.scv1sbq5r6yj
    # Handbook source = https://docs.google.com/document/d/1JoJa0oqDfW06vAQb3eBcAX37oG9p2g0hRO44vvCHv_Q/edit?tab=t.0
    # Scoring
    scoring__score_min                         = Decimal('67')  # From Handbook 2.8.2
    scoring__score_max                         = Decimal('83')  # From Handbook 2.8.2
    scoring__score_step                        = Decimal('1')
    scoring__reply_score_min                   = Decimal('33.5')  # From Handbook 2.8.2
    scoring__reply_score_max                   = Decimal('41.5')  # From Handbook 2.8.2
    scoring__reply_score_step                  = Decimal('0.5')
    scoring__maximum_margin                    = 0.0   # TODO= check this
    scoring__margin_includes_dissenters        = False  # From Rules 20.3.2
    # Draws
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = True
    draw_rules__draw_odd_bracket               = 'intermediate_bubble_up_down'  # From Rules 20.6
    draw_rules__draw_side_allocations          = 'balance'
    draw_rules__draw_pairing_method            = 'slide'  # From rules 20.9
    draw_rules__draw_avoid_conflicts           = 'one_up_one_down'  # From rules 10.6.4
    # Debate Rules
    debate_rules__substantive_speakers         = 3
    debate_rules__reply_scores_enabled         = True
    motions__motion_vetoes_enabled             = True
    debate_rules__side_names                   = 'gov-opp'
    # Standings Rules
    standings__team_standings_precedence       = ['wins', 'speaks_sum', 'margin_avg']
    # Feedback
    feedback__adj_min_score                    = 1.0   # Explicit in the rules
    feedback__adj_max_score                    = 10.0  # Explicit in the rules
    feedback__feedback_from_teams              = 'all-adjs' # Kinda a big deal
    # UI Options
    public_features__feedback_progress         = True  # Feedback is compulsory


class WSDCPreferences(AustralsPreferences):
    name         = _("WSDC Rules")
    show_in_list = True
    description  = _("3 vs 3 with replies, chosen motions, prop/opp side labels, "
        "and all adjudicators can receive feedback from teams.")

    # Speech types are ScoreCriterion.SpeechType values, spelled out here because
    # results.models can't be imported at module level (circular import).
    score_criteria = (
        ('Style', 'substantive', Decimal('24'), Decimal('32'), True),
        ('Content', 'substantive', Decimal('24'), Decimal('32'), True),
        ('Strategy', 'substantive', Decimal('12'), Decimal('16'), True),
        ('POIs', 'substantive', Decimal('-2'), Decimal('2'), False),
        ('Style', 'reply', Decimal('12'), Decimal('16'), True),
        ('Content', 'reply', Decimal('12'), Decimal('16'), True),
        ('Strategy', 'reply', Decimal('6'), Decimal('8'), True),
    )

    @staticmethod
    def _wsdc_score_criteria_match(tournament):
        actual = list(tournament.scorecriterion_set.order_by('seq').values_list(
            'seq', 'name', 'speech_type', 'weight', 'min_score', 'max_score', 'step', 'required',
        ))
        expected = [
            (seq, name, speech_type, 1.0, min_score, max_score, 0.5, required)
            for seq, (name, speech_type, min_score, max_score, required)
            in enumerate(WSDCPreferences.score_criteria, start=1)
        ]
        return actual == expected

    @staticmethod
    def _apply_wsdc_score_criteria(tournament):
        if WSDCPreferences._wsdc_score_criteria_match(tournament):
            return

        from django.db import transaction
        from results.models import ScoreCriterion

        with transaction.atomic():
            tournament.scorecriterion_set.all().delete()
            ScoreCriterion.objects.bulk_create([
                ScoreCriterion(
                    tournament=tournament,
                    name=name,
                    seq=seq,
                    speech_type=speech_type,
                    weight=1,
                    min_score=min_score,
                    max_score=max_score,
                    step=0.5,
                    required=required,
                )
                for seq, (name, speech_type, min_score, max_score, required)
                in enumerate(WSDCPreferences.score_criteria, start=1)
            ])

    @staticmethod
    def _wsdc_score_criteria_would_change(tournament):
        return not WSDCPreferences._wsdc_score_criteria_match(tournament)

    apply_actions = (
        PresetApplyAction(
            id='wsdc_score_criteria',
            label=_('Replace score criteria with the WSDC criteria'),
            apply=_apply_wsdc_score_criteria,
            default_enabled=True,
            would_change=_wsdc_score_criteria_would_change,
        ),
    )

    # Rules source: https://www.wsdcdebating.org/_files/ugd/669183_713c6d981c374df989d1d1d7854d2cd3.pdf
    # Score (strictly specified in the rules)
    scoring__score_min                         = Decimal('60')
    scoring__score_max                         = Decimal('80')
    scoring__score_step                        = Decimal('0.5')
    scoring__reply_score_min                   = Decimal('30.0')
    scoring__reply_score_max                   = Decimal('40.0')
    scoring__reply_score_step                  = Decimal('0.5')
    scoring__margin_includes_dissenters        = True # Important
    # Debates
    motions__motion_vetoes_enabled             = False # Single motions per round
    motions__enable_motions                    = False
    debate_rules__side_names                   = 'prop-opp'
    # Draws (exact mechanism is up to the host)
    # Draw source: https://www.wsdcdebating.org/_files/ugd/669183_31ca1b6263694aa7b36a7008d0e54b95.pdf
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = True # Rule 3.9
    draw_rules__draw_pairing_method            = 'random' # Rule 3.8
    draw_rules__draw_odd_bracket               = 'pullup_top' # Rule 3.7
    draw_rules__max_times_per_side             = 5
    # Tabbycat currently does not support WSDC-style pull up and so not fully support WSDC-style draw creation.
    # Hence, this below setting is the closest that we can manage to achive.
    # TODO: Update when Tabbycat can support WSDC pull-up.
    draw_rules__draw_side_allocations          = 'balance'
    draw_rules__draw_avoid_conflicts           = 'graph_one'
    draw_rules__draw_pullup_restriction        = 'lowest_ds_wins'
    # Standings
    standings__team_standings_precedence       = ['wins', 'num_adjs', 'speaks_avg'] # Rule 3.2 (2023 version)
    standings__speaker_standings_precedence    = ['average']  # speakers sub in/out
    # UI Options
    ui_options__show_team_institutions         = False
    ui_options__show_adjudicator_institutions  = False


class SDLFormatPreferences(PreferencesPreset):
    scoring__score_aggregation_function        = 'mean'
    data_entry__allow_self_split_ballots       = False
    name         = _("SDL Format")
    show_in_list = True
    description  = _("3 vs 3 with replies and cross-examinations, pre-allocated "
        "sides, private URL ballot entry, and SDL standings and draw rules.")

    # Built-in results.CriterionPreset, created by results migration 0024
    criterion_preset_name = 'SDA Default Criteria'

    @staticmethod
    def _get_criterion_preset():
        from results.models import CriterionPreset
        return CriterionPreset.objects.filter(name=SDLFormatPreferences.criterion_preset_name, builtin=True).first()

    @staticmethod
    def _sdl_score_criteria_would_change(tournament):
        from results.criterion_utils import tournament_matches_preset
        preset = SDLFormatPreferences._get_criterion_preset()
        return preset is None or not tournament_matches_preset(preset, tournament)

    @staticmethod
    def _apply_sdl_score_criteria(tournament):
        from results.criterion_utils import apply_preset_to_tournament, has_criterion_scores
        preset = SDLFormatPreferences._get_criterion_preset()
        if preset is None:
            logger.warning("Criterion preset %r not found, leaving criteria of %s unchanged",
                SDLFormatPreferences.criterion_preset_name, tournament)
            return
        if not SDLFormatPreferences._sdl_score_criteria_would_change(tournament):
            return
        # Replacing criteria cascades to the scores given on them
        if has_criterion_scores(tournament):
            logger.warning("Leaving criteria of %s unchanged because ballots already have criterion scores", tournament)
            return
        apply_preset_to_tournament(preset, tournament)

    apply_actions = (
        PresetApplyAction(
            id='sdl_score_criteria',
            label=_("Replace score criteria with the SDA Default Criteria preset "
                "(skipped if ballots already have criterion scores)"),
            apply=_apply_sdl_score_criteria,
            would_change=_sdl_score_criteria_would_change,
        ),
    )

    # Score Rules
    scoring__score_min                         = Decimal('10')
    scoring__score_max                         = Decimal('30')
    scoring__score_step                        = Decimal('1')
    scoring__reply_score_min                   = Decimal('8')
    scoring__reply_score_max                   = Decimal('24')
    scoring__reply_score_step                  = Decimal('1')
    scoring__cross_score_min                   = Decimal('8')
    scoring__cross_score_max                   = Decimal('24')
    scoring__cross_score_step                  = Decimal('1')
    scoring__margin_includes_dissenters        = False
    scoring__iron_person_behaviour             = 'minimum'

    # Draw Rules
    draw_rules__adj_min_voting_score           = 1.0
    draw_rules__adj_conflict_penalty           = 1000000
    draw_rules__adj_history_penalty            = 10000
    draw_rules__preformed_panel_mismatch_penalty = 10000000
    draw_rules__team_institution_penalty       = 1
    draw_rules__team_history_penalty           = 9999999999999
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = True
    draw_rules__pullup_debates_penalty         = 0
    draw_rules__side_penalty                   = 1000000000000000000
    draw_rules__pairing_penalty                = 10000000000000
    draw_rules__max_times_per_side             = 2
    draw_rules__draw_odd_bracket               = 'pullup_top'
    draw_rules__draw_side_allocations          = 'preallocated'
    draw_rules__draw_pairing_method            = 'fold'
    draw_rules__draw_avoid_conflicts           = 'one_up_one_down'
    draw_rules__draw_pullup_restriction        = 'none'
    draw_rules__draw_pullup_penalty            = 5
    draw_rules__bp_pullup_distribution         = 'anywhere'
    draw_rules__bp_position_cost               = 'entropy'
    draw_rules__bp_renyi_order                 = 1.0
    draw_rules__bp_position_cost_exponent      = 4.0
    draw_rules__bp_assignment_method           = 'hungarian_preshuffled'
    draw_rules__draw_skip_adj_checkins         = False
    draw_rules__no_panellist_position          = False
    draw_rules__no_trainee_position            = False
    draw_rules__trainees_to_assessors_only     = True
    draw_rules__bye_team_results               = 'average'
    draw_rules__bye_team_selection             = 'middle_odd_bracket'
    draw_rules__max_times_on_one_side          = 0

    # Feedback
    feedback__adj_min_score                    = 0.0
    feedback__adj_max_score                    = 3.0
    feedback__feedback_affects_adjudicator_scores = False
    feedback__feedback_paths                   = 'assessors'
    feedback__feedback_from_teams              = 'all-voting-adjs'
    feedback__show_missing_team_feedback       = True
    feedback__show_unexpected_feedback         = True
    feedback__show_unaccredited                = False

    # Debate Rules
    debate_rules__teams_in_debate              = 2
    debate_rules__ballots_per_debate_prelim    = 'per-adj'
    debate_rules__ballots_per_debate_elim      = 'per-adj'
    debate_rules__adjudicator_weighting        = 'weighted-to-three'
    debate_rules__winners_in_ballots           = 'high-points'
    debate_rules__speakers_in_ballots          = 'always'
    debate_rules__substantive_speakers         = 3
    debate_rules__reply_scores_enabled         = True
    debate_rules__cross_examinations_enabled   = True
    debate_rules__require_substantive_for_reply = True
    debate_rules__speaker_ranks                = 'none'
    debate_rules__preparation_time             = -1
    debate_rules__enable_forfeits              = True
    debate_rules__side_names                   = 'aff-neg'

    # Standings
    standings__standings_missed_debates        = 2
    standings__standings_missed_replies        = 2
    standings__exclude_iron_person_results     = True
    standings__team_standings_precedence       = ['wins', 'num_adjs', 'speaks_sum']
    standings__team_standings_extra_metrics    = []
    standings__speaker_standings_precedence    = ['total', 'average', 'trimmed_total']
    standings__speaker_standings_extra_metrics = []

    # Tab Release / Public Features
    public_features__public_schedule           = False
    public_features__feedback_progress         = False
    public_features__public_breaking_adjs      = False
    public_features__public_break_metrics_to_show = -1
    public_features__public_breaking_teams     = False
    public_features__public_record             = True
    public_features__public_team_standings     = False
    public_features__public_motions            = False
    public_features__public_results            = False
    public_features__public_draw               = 'current'
    public_features__public_side_allocations   = False
    public_features__public_break_categories   = False
    public_features__public_checkins           = False
    public_features__public_diversity          = False
    public_features__public_institutions_list  = False
    public_features__public_participants       = True
    public_features__search_engine_indexing    = 'all'

    # Data Entry
    data_entry__ballots_hide_motions           = False
    data_entry__individual_ballots             = True
    data_entry__enable_postponements           = False
    data_entry__feedback_return_location       = 'TBA'
    data_entry__score_return_location          = 'TBA'
    data_entry__ballots_confirm_digits         = True
    data_entry__checkin_window_venues          = 2.0
    data_entry__checkin_window_people          = 12.0
    data_entry__public_checkins_submit         = False
    data_entry__assistant_access               = 'all_areas'
    data_entry__enable_blind_checks            = False
    data_entry__disable_ballot_confirms        = False
    data_entry__ballot_export_format           = 'off'
    data_entry__slider_ballot_ui               = True
    data_entry__participant_feedback           = 'private-urls'
    data_entry__participant_ballots            = 'private-urls'

    # UI Options
    ui_options__show_seed_in_importer          = 'off'
    ui_options__show_speakers_in_draw          = True
    ui_options__show_adjudicator_institutions  = True
    ui_options__show_team_institutions         = False
    ui_options__show_emoji                     = True
    ui_options__participant_code_names         = 'off'
    ui_options__team_code_names                = 'off'
    ui_options__show_splitting_adjudicators    = False

    # Motions
    motions__enable_motion_reuse               = True
    motions__public_motions_order              = 'reverse'
    motions__show_motions_in_results           = True
    motions__motion_vetoes_enabled             = False
    motions__enable_motions                    = False

    @classmethod
    def configure_feedback_questions(cls, tournament):
        from django.contrib.contenttypes.models import ContentType
        from django.db import transaction

        from adjfeedback.models import AdjudicatorFeedbackQuestion

        existing = AdjudicatorFeedbackQuestion.objects.filter(tournament=tournament)
        existing_references = set(existing.values_list('reference', flat=True))
        if existing_references and existing_references != {'agree', 'comments'}:
            logger.info("Skipping SDL feedback question setup for %s because custom questions already exist", tournament)
            return

        content_type = ContentType.objects.get(app_label="adjfeedback", model="adjudicatorfeedback")

        scale_help = "1 - Úplne nesúhlasím, 10 - Úplne súhlasím"
        questions = [
            {
                "seq": 1,
                "text": "Súhlasíme s rozhodnutím",
                "name": "Súhlas s rozhodnutím",
                "reference": "suhlasime_s_rozhodnutim",
                "from_team": True,
                "from_adj": False,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.SINGLE_SELECT,
                "choices": ["Áno", "Nie"],
            },
            {
                "seq": 2,
                "text": "Debatu sme",
                "name": "Debatu sme",
                "reference": "debatu_sme",
                "from_team": True,
                "from_adj": False,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.SINGLE_SELECT,
                "choices": ["Vyhrali", "Prehrali"],
            },
            {
                "seq": 3,
                "text": "Rozhodnutie bolo podané jasne a zrozumiteľne",
                "name": "Jasnosť rozhodnutia",
                "reference": "rozhodnutie_jasne",
                "from_team": True,
                "from_adj": False,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.SINGLE_SELECT,
                "choices": [str(i) for i in range(1, 11)],
                "help_text": scale_help,
            },
            {
                "seq": 4,
                "text": "Spätná väzba bola prínosná",
                "name": "Prínos spätnej väzby",
                "reference": "spatna_vazba_prinosna",
                "from_team": True,
                "from_adj": False,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.SINGLE_SELECT,
                "choices": [str(i) for i in range(1, 11)],
                "help_text": scale_help,
            },
            {
                "seq": 5,
                "text": "Komentáre k rozhodnutiu",
                "name": "Komentáre k rozhodnutiu",
                "reference": "komentare_k_rozhodnutiu",
                "from_team": True,
                "from_adj": False,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.LONGTEXT,
            },
            {
                "seq": 6,
                "text": "Posudok",
                "name": "Posudok",
                "reference": "posudok",
                "from_team": False,
                "from_adj": True,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.SINGLE_SELECT,
                "choices": ["Pozitívny", "Neutrálny", "Negatívny"],
            },
            {
                "seq": 7,
                "text": "Komentáre",
                "name": "Komentáre",
                "reference": "komentare_rozhodca",
                "from_team": False,
                "from_adj": True,
                "answer_type": AdjudicatorFeedbackQuestion.AnswerType.LONGTEXT,
                "required": False,
            },
        ]

        with transaction.atomic():
            existing.delete()

            for question_spec in questions:
                question = question_spec.copy()
                AdjudicatorFeedbackQuestion.objects.create(
                    tournament=tournament,
                    for_content_type=content_type,
                    required=question.pop("required", True),
                    min_value=question.pop("min_value", None),
                    max_value=question.pop("max_value", None),
                    choices=question.pop("choices", []),
                    help_text=question.pop("help_text", ""),
                    **question,
                )


class JDLFormatPreferences(SDLFormatPreferences):
    name         = _("JDL 2nd Category")
    description  = _("2 vs 2 with replies, no cross-examinations, pre-allocated "
        "sides, private URL ballot entry, and JDL-style standings and draw rules.")

    debate_rules__substantive_speakers         = 2
    debate_rules__cross_examinations_enabled   = False


class JDLFirstCategoryPreferences(JDLFormatPreferences):
    name         = _("JDL 1st Category")
    description  = _("One-speaker JDL format with one team per room, no opponent, "
        "pre-allocated affirmative/negative sides, and score-based standings.")

    scoring__margin_includes_dissenters        = True

    draw_rules__draw_side_allocations          = 'preallocated'
    draw_rules__bye_team_selection             = 'off'

    debate_rules__teams_in_debate              = 1
    debate_rules__solo_speech_format           = True
    debate_rules__winners_in_ballots           = 'none'
    debate_rules__substantive_speakers         = 1
    debate_rules__reply_scores_enabled         = False
    debate_rules__cross_examinations_enabled   = False
    debate_rules__require_substantive_for_reply = False
    debate_rules__side_names                   = 'aff-neg'

    data_entry__individual_ballots             = False
    data_entry__ballot_export_format           = 'jdl_first_category'

    standings__team_standings_precedence       = ['speaks_sum', 'num_adjs']
    standings__team_standings_extra_metrics    = []
    standings__speaker_standings_extra_metrics = []


class NonLeagueTournamentsPreferences(SDLFormatPreferences):
    name         = _("Non-league tournaments (GJH Open, MDIK Open)")
    description  = _("SDL format without cross-examinations, used for non-league "
        "tournaments such as GJH Open and MDIK Open.")

    debate_rules__cross_examinations_enabled   = False


class APDAPreferences(PreferencesPreset):
    name = _("APDA Rules")
    show_in_list = True
    description = _("2 vs 2 with speech rankings and byes")

    @staticmethod
    def _apda_apply_seed_first_prelim_draw(tournament):
        Round = tournament.round_set.model  # noqa: N806
        first = tournament.round_set.filter(stage=Round.Stage.PRELIMINARY).order_by('seq').first()
        if first is None:
            return
        first.draw_type = Round.DrawType.SEEDED
        first.save(update_fields=['draw_type'])

    @staticmethod
    def _apda_seed_first_prelim_would_change(tournament):
        Round = tournament.round_set.model  # noqa: N806
        first = tournament.round_set.filter(stage=Round.Stage.PRELIMINARY).order_by('seq').first()
        return first is not None and first.draw_type != Round.DrawType.SEEDED

    apply_actions = (
        PresetApplyAction(
            id='seed_first_prelim_draw',
            label=_('Set round 1 preliminary draw type to Seeded'),
            apply=_apda_apply_seed_first_prelim_draw,
            default_enabled=True,
            would_change=_apda_seed_first_prelim_would_change,
        ),
    )

    scoring__score_min                         = Decimal('15')
    scoring__score_max                         = Decimal('40')
    motions__motion_vetoes_enabled             = False # Single motions per round
    motions__enable_motions                    = False
    draw_rules__draw_odd_bracket               = 'pullup_bottom'
    draw_rules__team_institution_penalty       = 1000
    draw_rules__team_history_penalty           = 100000
    draw_rules__draw_pairing_method            = 'fold'
    draw_rules__draw_pullup_restriction        = 'least_to_date'
    draw_rules__bye_team_results               = 'points'
    draw_rules__bye_team_selection             = 'lowest'
    draw_rules__draw_avoid_conflicts           = 'graph'
    draw_rules__pullup_debates_penalty         = 10000
    draw_rules__side_penalty                   = 100
    draw_rules__pairing_penalty                = 1
    debate_rules__ballots_per_debate_prelim    = 'per-debate'
    debate_rules__ballots_per_debate_elim      = 'per-debate'
    debate_rules__winners_in_ballots           = 'tied-points'
    debate_rules__speakers_in_ballots          = 'prelim'
    debate_rules__substantive_speakers         = 2
    debate_rules__side_names                   = 'gov-opp'
    debate_rules__reply_scores_enabled         = False
    debate_rules__speaker_ranks                = 'any'
    standings__speaker_standings_precedence    = ['average', 'srank', 'trimmed_mean']
    ui_options__show_seed_in_importer          = 'title'


class RoundRobinTwoTeam(PreferencesPreset):
    name = _("Round-robin (two-team)")
    show_in_list = False
    description = _("Two teams per room, preliminary rounds use round-robin (no random first round). "
        "Conflict-avoidance options are less relevant because pairings are fixed by schedule.")

    debate_rules__teams_in_debate = 2
    draw_rules__avoid_team_history = False
    draw_rules__avoid_same_institution = False
    ui_options__show_seed_in_importer = 'numeric'


class RoundRobinBP(PreferencesPreset):
    name = _("Round-robin (British Parliamentary)")
    show_in_list = False
    description = _("BP with preset balanced round-robin tables for 16 or 28 teams. "
        "Assign every team a unique seed from 1 to n before drawing.")

    debate_rules__teams_in_debate = 4
    draw_rules__avoid_team_history = False
    draw_rules__avoid_same_institution = False
    ui_options__show_seed_in_importer = 'numeric'


class PublicSpeaking(PreferencesPreset):
    name = _("Public Speaking")
    show_in_list = True
    description = _("Arbitrary number of teams per room, one speech each, no team points")

    @staticmethod
    def apply_all_draws_random(tournament):
        Round = tournament.round_set.model  # noqa: N806
        return tournament.round_set.filter(stage=Round.Stage.PRELIMINARY).update(draw_type=Round.DrawType.RANDOM)

    @staticmethod
    def are_some_draws_not_random(tournament):
        Round = tournament.round_set.model  # noqa: N806
        return tournament.round_set.filter(stage=Round.Stage.PRELIMINARY).exclude(draw_type=Round.DrawType.RANDOM).exists()

    apply_actions = (
        PresetApplyAction(
            id='all_draws_random',
            label=_('Set all preliminary draws to random (no power-pairing)'),
            apply=apply_all_draws_random,
            default_enabled=True,
            would_change=are_some_draws_not_random,
        ),
    )

    scoring__score_min                         = Decimal('50')
    scoring__score_max                         = Decimal('99')
    scoring__score_step                        = Decimal('1')
    scoring__maximum_margin                    = 0.0
    scoring__margin_includes_dissenters        = True  # Disables win/rank calculations
    # Debate Rules
    debate_rules__substantive_speakers         = 1
    debate_rules__teams_in_debate              = 6
    debate_rules__ballots_per_debate_prelim    = 'per-adj'
    debate_rules__ballots_per_debate_elim      = 'per-adj'
    debate_rules__speakers_in_ballots          = 'prelim'
    debate_rules__side_names                   = '1-2'
    debate_rules__reply_scores_enabled         = False
    motions__motion_vetoes_enabled             = False
    motions__enable_motions                    = False
    # Draw Rules
    draw_rules__avoid_same_institution         = False
    draw_rules__avoid_team_history             = False
    # Standings
    standings__team_standings_precedence       = ['speaks_avg']


class KarlPopperPreferences(PreferencesPreset):
    debate_rules__adjudicator_weighting        = 'tabbycat-default'
    debate_rules__cross_examinations_enabled   = False
    debate_rules__solo_speech_format           = False
    name         = _("Karl Popper (Czechia)")
    show_in_list = True
    description  = _("3 vs 3 with no reply speeches, median scoring, self-split "
        "ballots, and a penalty-weighted draw.")

    # Scoring
    scoring__score_min                         = Decimal('50')
    scoring__score_max                         = Decimal('100')
    scoring__margin_includes_dissenters        = True
    scoring__score_aggregation_function        = 'median'
    # Debate Rules
    debate_rules__teams_in_debate              = 2
    debate_rules__substantive_speakers         = 3
    debate_rules__side_names                   = 'aff-neg'
    debate_rules__ballots_per_debate_prelim    = 'per-adj'
    debate_rules__ballots_per_debate_elim      = 'per-adj'
    debate_rules__reply_scores_enabled         = False
    debate_rules__require_substantive_for_reply = False
    debate_rules__winners_in_ballots           = 'high-points'
    debate_rules__preparation_time             = 60
    debate_rules__enable_forfeits              = True
    motions__enable_motions                    = False
    motions__motion_vetoes_enabled             = False
    motions__enable_motion_reuse               = True
    # Draw Rules (penalty-weighted, as with APDA)
    draw_rules__draw_odd_bracket               = 'pullup_top'
    draw_rules__draw_pairing_method            = 'adjacent'
    draw_rules__draw_avoid_conflicts           = 'graph'
    draw_rules__draw_pullup_restriction        = 'lowest_ds_wins'
    draw_rules__draw_pullup_penalty            = 100
    draw_rules__bye_team_results               = 'points'
    draw_rules__bye_team_selection             = 'lowest'
    draw_rules__adj_min_voting_score           = 1.0
    draw_rules__adj_conflict_penalty           = 10000
    draw_rules__adj_history_penalty            = 1
    draw_rules__preformed_panel_mismatch_penalty = 10
    draw_rules__team_institution_penalty       = 100
    draw_rules__team_history_penalty           = 10000
    draw_rules__pullup_debates_penalty         = 100
    draw_rules__side_penalty                   = 10000
    # Standings Rules
    standings__standings_missed_debates        = 2
    standings__team_standings_precedence       = ['wins', 'num_adjs', 'wbw', 'speaks_sum', 'draw_strength']
    standings__team_standings_extra_metrics    = ['speaks_ind_avg']
    # Feedback Rules
    feedback__adj_max_score                    = 6.0
    feedback__feedback_paths                   = 'no-adjs'
    feedback__feedback_from_teams              = 'all-adjs'
    feedback__show_unaccredited                = True
    # Participant Data Entry -- leave the "Participant Data Entry" dropdown set
    # to "Disabled" when using this preset, since it sets ballots and feedback
    # to different methods and either dropdown option would overwrite that.
    data_entry__participant_ballots            = 'private-urls'
    data_entry__participant_feedback           = 'public'
    data_entry__public_checkins_submit         = True
    data_entry__individual_ballots             = True
    data_entry__allow_self_split_ballots       = True
    # Public Features -- leave the "Public Configuration" dropdown set to
    # "Disable Public Information" when using this preset, for the same reason.
    public_features__public_participants       = True
    public_features__public_institutions_list  = True
    public_features__public_draw               = 'current'
    public_features__public_motions            = True
    public_features__public_record             = False
    # UI Options
    ui_options__show_team_institutions         = False
    ui_options__show_adjudicator_institutions  = True


class PublicInformation(PreferencesPreset):
    name         = _("Public Information Options")
    show_in_list = False
    description  = _("For tournaments hosted online: this sets it up so that "
        "people can access the draw and other generally useful information "
        "via the tab site.")

    public_features__public_draw               = 'current'
    public_features__public_break_categories   = True
    public_features__public_results            = True
    public_features__public_motions            = True
    public_features__public_team_standings     = True


class TabRelease(PreferencesPreset):
    name         = _("Tab Release Options")
    show_in_list = False
    description  = _("For when a tab is ready to be released. This will publicly "
        "display the results of all rounds, the team tab, the speaker tab, etc")

    tab_release__team_tab_released             = True
    tab_release__speaker_tab_released          = True
    tab_release__motion_tab_released           = True
    tab_release__ballots_released              = True
    tab_release__all_results_released          = True
    public_features__public_diversity          = True
    public_features__public_results            = True
    public_features__public_breaking_teams     = True
    public_features__public_breaking_adjs      = True
    # Disable
    public_features__public_checkins           = False
    public_features__public_team_standings     = False
    public_features__public_draw               = 'off'
    public_features__public_break_categories   = False


class PrivateURLs(PreferencesPreset):
    name = _("Use Private URLs")
    show_in_list = False
    description = _("Enables participant data entry through private URLs.")

    data_entry__participant_ballots            = 'private-urls'
    data_entry__participant_feedback           = 'private-urls'


class PublicForms(PreferencesPreset):
    name = _("Use Public Forms")
    show_in_list = False
    description = _("Enables participant data entry through public forms.")

    data_entry__participant_ballots            = 'public'
    data_entry__participant_feedback           = 'public'
