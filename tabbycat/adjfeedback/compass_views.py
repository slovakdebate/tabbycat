"""JSON version of the adjudicators' private-URL feedback page, for the Compass app."""

from html import unescape

from django import forms
from django.http import Http404, JsonResponse
from django.utils.html import strip_tags
from django.utils.translation import gettext as _, gettext_lazy

from draw.models import Debate
from options.utils import use_team_code_names_data_entry
from results.compass_views import CompassJsonMixin, debate_info, error_response

from .views import AdjudicatorAddFeedbackByRandomisedUrlView


def serialize_question(bound_field):
    field, widget = bound_field.field, bound_field.field.widget
    data = {
        'name': bound_field.html_name,
        'label': strip_tags(str(bound_field.label)).rstrip('*'),
        'help_text': str(field.help_text),
        'optional': not field.required,
        'value': "",
    }
    if isinstance(widget, forms.CheckboxSelectMultiple):  # also a RadioSelect
        data['type'] = 'multiple'
    elif isinstance(widget, forms.Textarea):
        data['type'] = 'textarea'
    else:
        data['type'] = widget.attrs.get('type') or widget.input_type
    if data['type'] in ('select', 'radio', 'multiple'):
        data['choices'] = [["" if key is None else str(key), strip_tags(str(text))] for key, text in widget.choices]
    elif data['type'] == 'number':
        data.update({key: str(widget.attrs[key]) for key in ('min', 'max', 'step') if key in widget.attrs})
    return data


class CompassFeedbackView(CompassJsonMixin, AdjudicatorAddFeedbackByRandomisedUrlView):
    """Describes the feedback form for one debate on GET, and submits it on POST."""

    not_found_message = gettext_lazy("You can't give feedback on anyone in this debate.")

    def render_page_disabled_error_page(self):
        return error_response(_("Feedback can't be given with private URLs in this tournament."), 403)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        blank, *rounds = form.fields['target'].choices
        prefix = f"{self.kwargs['debate_id']}-"
        targets = [choice for _round, choices in rounds for choice in choices if choice[0].startswith(prefix)]
        if not targets:
            raise Http404
        form.fields['target'].choices = [blank, *targets]
        return form

    def render_to_response(self, context, **response_kwargs):
        debate = Debate.objects.select_related('round', 'venue').get(pk=self.kwargs['debate_id'])
        return JsonResponse({
            'debate': debate_info(debate, use_team_code_names_data_entry(self.tournament, False)),
            'introduction': unescape(strip_tags(self.tournament.pref('feedback_introduction'))).strip(),
            'fields': [serialize_question(field) for field in context['form']],
        })

    def form_invalid(self, form):
        return JsonResponse({'errors': form.errors}, status=422)

    def form_valid(self, form):
        super().form_valid(form)
        return JsonResponse({'ok': True}, status=201)
