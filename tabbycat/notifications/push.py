"""Sends push notifications to adjudicators."""

import json
import logging

from django.utils.translation import override

from utils.misc import reverse_tournament

from .models import ParticipantWebPushDevice

logger = logging.getLogger(__name__)


def send_to_adjudicators(tournament, base_url, adj_ids, compose):
    """Sends to each of the adjudicators' devices what `compose(adj_id)`, called in the device's language,
    returns as a title and a message. Opening it leads to the adjudicator's private URL."""
    for device in ParticipantWebPushDevice.objects.filter(
            participant__in=adj_ids, tournament=tournament, active=True).select_related('participant'):
        try:
            with override(device.language or 'en'):
                title, message = compose(device.participant_id)
                device.send_message(json.dumps({
                    'title': title,
                    'message': message,
                    'url': base_url + reverse_tournament('privateurls-person-index', tournament,
                        kwargs={'url_key': device.participant.url_key}),
                }))
        except Exception:
            # The others must still get theirs.
            logger.exception("Notifying adjudicator %s failed", device.participant_id)
