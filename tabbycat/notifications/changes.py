"""Notifies adjudicators whose assignment changes after the draw was released."""

import json
import logging

from django.db import transaction
from django.utils.translation import gettext as _, override

from adjallocation.models import DebateAdjudicator
from draw.models import Debate
from draw.utils import assignment_message
from options.utils import use_team_code_names
from tournaments.models import Round
from utils.misc import reverse_tournament

from .models import ParticipantWebPushDevice, ReleasedAssignments

SETTLE_SECONDS = 60
BATCH_SIZE = 20  # adjudicators per check, so that a restart while sending loses little

logger = logging.getLogger(__name__)


def current_assignments(round):
    """Each adjudicator's debates in the round, by adjudicator ID. It is stored as JSON, so IDs are strings."""
    assignments = {}
    debateadjs = DebateAdjudicator.objects.filter(debate__round=round).select_related('debate').prefetch_related(
        'debate__debateteam_set').order_by('debate_id')
    for da in debateadjs:
        assignments.setdefault(str(da.adjudicator_id), []).append({
            'debate': da.debate_id,
            'venue': da.debate.venue_id,
            'role': da.type,
            'teams': sorted(dt.team_id for dt in da.debate.debateteam_set.all() if dt.team_id),
        })
    return assignments


def remember_release(round, base_url):
    ReleasedAssignments.objects.update_or_create(round=round,
        defaults={'base_url': base_url, 'sent': current_assignments(round)})


def tick(pending, now):
    """Notifies adjudicators whose assignment differs from what they were last told, once it has stayed the
    same for `SETTLE_SECONDS`. `pending` keeps, between calls, what is waiting and since when.
    Returns the number of adjudicators with a settled change."""
    settled = 0
    waiting = set()
    rounds = Round.objects.filter(draw_status=Round.Status.RELEASED, completed=False, released_assignments__isnull=False)
    for round_id in rounds.values_list('pk', flat=True):
        with transaction.atomic():
            released = ReleasedAssignments.objects.select_for_update().get(round_id=round_id)
            # The draw may have been unreleased while waiting for the lock.
            round = rounds.select_related('tournament').filter(pk=round_id).first()
            if round is None:
                continue
            current = current_assignments(round)
            changes = {}
            for adj_id in released.sent.keys() | current.keys():
                old, new = released.sent.get(adj_id, []), current.get(adj_id, [])
                if old == new:
                    continue
                key = (round_id, adj_id)
                if key not in pending or pending[key][0] != new:
                    pending[key] = (new, now)
                if now - pending[key][1] < SETTLE_SECONDS or len(changes) >= BATCH_SIZE:
                    waiting.add(key)
                else:
                    changes[adj_id] = (old, new)
            if changes:
                for adj_id in changes:
                    released.sent.pop(adj_id, None)
                    if adj_id in current:
                        released.sent[adj_id] = current[adj_id]
                released.save(update_fields=['sent'])
        # Saved first, so that a failure while sending can't repeat a notification.
        if changes:
            send_changes(round, released.base_url, changes)
            settled += len(changes)

    for key in pending.keys() - waiting:
        del pending[key]
    return settled


def send_changes(round, base_url, changes):
    # A confirmed ballot means the debate is over, and the tab team is only correcting records.
    over = set(round.debate_set.filter(result_status=Debate.STATUS_CONFIRMED).values_list('pk', flat=True))
    adj_ids = []
    for adj_id, (old, new) in changes.items():
        if [a for a in old if a['debate'] not in over] != [a for a in new if a['debate'] not in over]:
            adj_ids.append(adj_id)

    debateadjs = {}
    for da in DebateAdjudicator.objects.filter(debate__round=round, adjudicator__in=adj_ids).exclude(
            debate__in=over).select_related('debate__venue', 'debate__round__tournament').prefetch_related(
            'debate__venue__venuecategory_set', 'debate__debateteam_set__team').order_by('debate_id'):
        debateadjs.setdefault(da.adjudicator_id, []).append(da)

    tournament = round.tournament
    use_code_names = use_team_code_names(tournament, admin=False)
    for device in ParticipantWebPushDevice.objects.filter(
            participant__in=adj_ids, tournament=tournament).select_related('participant'):
        try:
            with override(device.language or 'en'):
                message = "\n".join(
                    assignment_message(da.debate, da, da.debate.matchup_codes if use_code_names else da.debate.matchup)
                    for da in debateadjs.get(device.participant_id, [])
                ) or _("You no longer have a debate in this round.")
                device.send_message(json.dumps({
                    'title': _("%(tournament)s - %(round)s") % {'tournament': tournament.short_name, 'round': round.name},
                    'message': _("Change: %(assignment)s") % {'assignment': message},
                    'url': base_url + reverse_tournament('privateurls-person-index', tournament,
                        kwargs={'url_key': device.participant.url_key}),
                }))
        except Exception:
            # The others must still get theirs.
            logger.exception("Notifying adjudicator %s of a change failed", device.participant_id)
