"""How duplicate (iron-person, "ghost") speeches count towards team scores.

Controlled by the ``iron_person_behaviour`` tournament preference:

 - ``count``: the duplicate speech counts with the score it was given.
 - ``exclude``: the duplicate speech is left out of the team score.
 - ``minimum``: the duplicate speech counts with the lowest score allowed for
   that speech. With score criteria, every criterion the adjudicator filled in
   counts at its minimum (times its weight); optional criteria left blank stay
   blank. Without criteria, the minimum substantive or reply score is used.

This only affects team scores (and margins, which derive from them). Speaker
scores, speaker standings and the decision on the ballot are never affected.
"""

from decimal import Decimal

from django.db.models import Q

from draw.types import DebateSide

IRON_PERSON_COUNT = 'count'
IRON_PERSON_EXCLUDE = 'exclude'
IRON_PERSON_MINIMUM = 'minimum'


def iron_person_mode(tournament):
    return tournament.pref('iron_person_behaviour')


def _as_type_of(value, like):
    """Return `value` (a Decimal) as the numeric type of `like`, so that it can
    be added to the other scores without mixing Decimal and float."""
    if isinstance(like, Decimal):
        return value
    return float(value)


def minimum_speech_score(tournament, position, criteria_scores, raw_score=None):
    """Lowest score allowed for the speech in `position`.

    `criteria_scores` maps each criterion that applies to this position to the
    score given for it on the sheet (None if left blank). It is empty when the
    position doesn't use criteria. Returns None if a required criterion is
    blank, mirroring `ScoresMixin.get_score()`.

    Optional criteria left blank stay blank (contribute 0). Per-adjudicator
    ballot forms store a blank optional criterion as 0, so an optional
    criterion scored 0 is treated as blank too. (If its minimum is 0, the
    result is the same either way.)"""
    if criteria_scores:
        total = Decimal(0)
        for criterion, score in criteria_scores.items():
            required = getattr(criterion, 'required', True)
            if score is None:
                if required:
                    return None
                continue
            if not required and score == 0:
                continue
            total += Decimal(str(criterion.min_score)) * Decimal(str(criterion.weight))
    else:
        reply_position = tournament.reply_position
        if reply_position is not None and position == reply_position:
            total = Decimal(str(tournament.pref('reply_score_min')))
        else:
            total = Decimal(str(tournament.pref('score_min')))

    return _as_type_of(total, raw_score)


def teamscore_speech_score(tournament, position, raw_score, ghost, criteria_scores, mode=None):
    """What a speech contributes to its team's score.

    Returns None if the score is unknown (incomplete sheet)."""
    if not ghost:
        return raw_score
    if mode is None:
        mode = iron_person_mode(tournament)
    if mode == IRON_PERSON_EXCLUDE:
        return 0
    if mode == IRON_PERSON_MINIMUM:
        if raw_score is None:
            return None
        return minimum_speech_score(tournament, position, criteria_scores, raw_score)
    return raw_score


# ------------------------------------------------------------------------------
# Excluding iron-person rounds from wins and ballots
# ------------------------------------------------------------------------------
#
# Controlled by the ``exclude_iron_person_results`` tournament preference. When
# on, a team's TeamScore from a debate in which it had a duplicate speech
# (``has_ghost``) doesn't count towards its wins, points or ballots in the
# standings, breaks and season breaks. The draw still counts it. Nothing is
# changed in the database; the filter is applied when results are read. Byes
# are never excluded: their duplicates come from short rosters, not speeches.

def excludes_iron_person_results(tournament):
    return tournament is not None and bool(tournament.pref('exclude_iron_person_results'))


def counted_result_q(teamscore_prefix, side_field):
    """Q for TeamScore rows whose wins, points and ballots count.

    `teamscore_prefix` is the lookup path to the TeamScore (ending in "__", or
    "" for a TeamScore queryset), `side_field` the lookup to its DebateTeam's
    side. Only positive lookups are used, so this stays a per-row condition
    inside conditional aggregations across relations."""
    return (
        Q(**{teamscore_prefix + 'has_ghost': False}) |
        Q(**{teamscore_prefix + 'has_ghost__isnull': True}) |
        Q(**{side_field: DebateSide.BYE})
    )


def counts_result(teamscore):
    """Python equivalent of `counted_result_q()` for one TeamScore."""
    return not teamscore.has_ghost or teamscore.debate_team.side == DebateSide.BYE
