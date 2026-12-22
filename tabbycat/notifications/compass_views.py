from django import forms
from django.conf import settings
from django.core.validators import URLValidator
from django.db import transaction
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.generic import View

from participants.models import Adjudicator
from results.compass_views import CompassJsonMixin, error_response
from tournaments.mixins import PersonalizablePublicTournamentPageMixin, SingleObjectByRandomisedUrlMixin

from .models import ParticipantWebPushDevice


class CompassPushForm(forms.ModelForm):
    endpoint = forms.CharField(validators=[URLValidator(schemes=['https'])])
    language = forms.ChoiceField(choices=settings.LANGUAGES)

    class Meta:
        model = ParticipantWebPushDevice
        fields = ('p256dh', 'auth', 'language')


class CompassPushView(CompassJsonMixin, SingleObjectByRandomisedUrlMixin, PersonalizablePublicTournamentPageMixin, View):
    """Gives Compass the public push key on GET, and registers a judge's device on POST."""

    model = Adjudicator
    allow_null_tournament = True

    def is_page_enabled(self, tournament):
        return True

    def get(self, request, *args, **kwargs):
        self.get_object()
        key = settings.PUSH_NOTIFICATIONS_SETTINGS.get('application_server_key')
        return JsonResponse({'key': key if settings.ENABLE_PUSH_NOTIFICATIONS else None})

    def post(self, request, *args, **kwargs):
        adjudicator = self.get_object()
        form = CompassPushForm(request.POST)
        if not form.is_valid():
            return error_response(_("Invalid device."), 400)

        device = form.save(commit=False)
        device.registration_id = form.cleaned_data['endpoint']
        device.participant = adjudicator
        device.tournament = self.tournament
        with transaction.atomic():
            Adjudicator.objects.select_for_update(of=('self',)).get(pk=adjudicator.pk)  # one registration at a time
            # The device may have been deactivated, or used by another judge.
            ParticipantWebPushDevice.objects.filter(
                registration_id=device.registration_id, tournament=self.tournament).delete()
            device.save()
        return JsonResponse({}, status=201)
