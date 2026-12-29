from django.utils.translation import ngettext


def opposite_side(side: int, teams_in_debate: int) -> int:
    """Returns the side that is the "opposite" of the given side, for the
    purpose of side-balancing tools. For 2-team formats this swaps
    affirmative/negative (0<->1). For BP (4-team) formats this swaps
    opening government with closing opposition, and opening opposition
    with closing government (0<->3, 1<->2) — i.e. government-role sides
    swap with opposition-role sides, and opening swaps with closing.
    """
    return teams_in_debate - 1 - side


def assignment_message(debate, debateadj, matchup):
    """The assignment as told to the adjudicator in a push notification."""
    n = 1 if debateadj.type == 'C' else 2
    if debate.venue is None:
        return ngettext(
            "You are the %(type)s, room to be announced: %(matchup)s",
            "You are a %(type)s, room to be announced: %(matchup)s", n,
        ) % {'type': debateadj.get_type_display(), 'matchup': matchup}
    return ngettext(
        "You are the %(type)s in %(venue)s, adjudicating %(matchup)s",
        "You are a %(type)s in %(venue)s, adjudicating %(matchup)s", n,
    ) % {
        'type': debateadj.get_type_display(),
        'venue': debate.venue.display_name,
        'matchup': matchup,
    }
