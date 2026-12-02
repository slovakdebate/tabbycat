from django.db.models import Avg, Value
from django.db.models.functions import Coalesce

from adjallocation.models import DebateAdjudicator
from adjfeedback.models import AdjudicatorFeedback
from participants.models import Adjudicator, Team
from results.ironperson import excludes_iron_person_results
from standings.teams import PointsMetricAnnotator, WinsMetricAnnotator


def populate_win_counts(teams, round=None, for_draw=False):
    """Populates the `_win_count` and `_points` attributes of the teams in
    `teams`. Operates in-place.

    Unless `for_draw` is True (the counts are used for the draw or its
    brackets), iron-person rounds are left out when the tournament excludes
    them from wins and ballots (see results/ironperson.py)."""

    teams_by_id = {team.id: team for team in teams}
    if not teams_by_id:
        return

    tournament = round.tournament if round is not None else next(iter(teams_by_id.values())).tournament
    exclude = not for_draw and excludes_iron_person_results(tournament)
    wins_annotator = WinsMetricAnnotator()
    points_annotator = PointsMetricAnnotator()
    wins_annotator.exclude_iron_person_results = exclude
    points_annotator.exclude_iron_person_results = exclude

    teams_annotated = Team.objects.filter(id__in=teams_by_id.keys()).annotate(
        win_count_annotation=wins_annotator.get_annotation(round=round),
        points_annotation=Coalesce(points_annotator.get_annotation(round=round), Value(0)),
    )

    for team in teams_annotated:
        teams_by_id[team.id]._wins_count = team.win_count_annotation
        teams_by_id[team.id]._points = team.points_annotation


def populate_feedback_scores(adjudicators):
    """Populates the `_feedback_score_cache` attribute of the adjudicators
    in `adjudicators`.
    Operates in-place."""

    adjs_by_id = {adj.id: adj for adj in adjudicators}

    adjfeedbacks = AdjudicatorFeedback.objects.filter(
        adjudicator_id__in=adjs_by_id.keys(),
        confirmed=True,
        ignored=False,
    ).exclude(source_adjudicator__type=DebateAdjudicator.TYPE_TRAINEE)

    adjs_annotated = Adjudicator.objects.filter(
        id__in=adjs_by_id.keys(),
        adjudicatorfeedback__in=adjfeedbacks,
    ).annotate(feedback_score_annotation=Avg('adjudicatorfeedback__score'))

    for adj in adjs_annotated:
        adjs_by_id[adj.id]._feedback_score_cache = adj.feedback_score_annotation

    for adj in adjudicators:
        if not hasattr(adj, '_feedback_score_cache'):
            adj._feedback_score_cache = None
