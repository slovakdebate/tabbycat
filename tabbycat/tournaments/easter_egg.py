"""MDIK easter egg.

* The Konami code (see templates/js-bundles/konami.js) fetches `konami_view`,
  which reveals the link to the tournament named by EASTER_EGG_TOURNAMENT_SLUG.
* That tournament is hidden everywhere else: `Tournament.objects` excludes it
  (see VisibleTournamentManager), and `hide_in_admin` scrubs it and all of its
  data from the Django admin. Its own pages still work when you know the URL.

The slug comes from an env var so it never appears in the (public) repository.
"""
from functools import lru_cache

from django.conf import settings
from django.contrib.admin import RelatedFieldListFilter
from django.contrib.admin.utils import get_fields_from_path
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .models import Tournament


def secret_slug():
    return getattr(settings, 'EASTER_EGG_TOURNAMENT_SLUG', '')


@never_cache
@require_GET
def konami_view(request):
    slug = secret_slug()
    tournament = Tournament.all_objects.filter(slug=slug).first() if slug else None
    if tournament is None:
        return JsonResponse({'url': None})
    return JsonResponse({'url': tournament.get_public_url(), 'name': tournament.name})


# ==============================================================================
# Admin scrubbing
# ==============================================================================

@lru_cache(maxsize=None)
def tournament_path(model, depth=4):
    """ORM path from `model` to its Tournament (e.g. 'debate__round__tournament'),
    following forward foreign keys breadth-first; None if there is none."""
    if model is Tournament:
        return ''
    frontier = [(model, '')]
    seen = {model}
    for _ in range(depth):
        next_frontier = []
        for current, prefix in frontier:
            for field in current._meta.get_fields():
                if not (field.is_relation and field.concrete and (field.many_to_one or field.one_to_one)):
                    continue
                path = prefix + field.name
                if field.related_model is Tournament:
                    return path
                if field.related_model not in seen:
                    seen.add(field.related_model)
                    next_frontier.append((field.related_model, path + '__'))
        frontier = next_frontier
    return None


def hide_secret(qs):
    slug = secret_slug()
    if not slug:
        return qs
    path = tournament_path(qs.model)
    if path is None:
        return qs
    if path == '':
        return qs.exclude(slug=slug)
    return qs.exclude(**{path + '__slug': slug})


class HidingRelatedFieldListFilter(RelatedFieldListFilter):
    def field_choices(self, field, request, model_admin):
        choices = super().field_choices(field, request, model_admin)
        hidden = set(field.related_model._base_manager.exclude(
            pk__in=hide_secret(field.related_model._base_manager.all()).values('pk'),
        ).values_list('pk', flat=True))
        return [(pk, label) for pk, label in choices if pk not in hidden]


def _wrap_list_filter(model, list_filter):
    wrapped = []
    for item in list_filter:
        if isinstance(item, str):
            try:
                field = get_fields_from_path(model, item)[-1]
            except Exception:
                field = None
            if field is not None and field.is_relation and tournament_path(field.related_model) is not None:
                item = (item, HidingRelatedFieldListFilter)
        wrapped.append(item)
    return wrapped


def _scrub_form_class(form_class):
    """Subclass a form so every model-choice field hides the secret tournament's objects."""
    if form_class is None or getattr(form_class, '_easter_egg_scrubbed', False):
        return form_class

    def scrubbing_init(self, *args, **kwargs):
        form_class.__init__(self, *args, **kwargs)
        for field in self.fields.values():
            queryset = getattr(field, 'queryset', None)
            if queryset is not None:
                field.queryset = hide_secret(queryset)

    return type(form_class.__name__, (form_class,), {'__init__': scrubbing_init, '_easter_egg_scrubbed': True})


def _patch_inline(inline):
    get_formset = inline.get_formset

    def patched_get_formset(request, obj=None, **kwargs):
        formset = get_formset(request, obj, **kwargs)
        formset.form = _scrub_form_class(formset.form)
        return formset
    inline.get_formset = patched_get_formset
    return inline


def _patch(model_admin):
    get_queryset = model_admin.get_queryset
    get_list_filter = model_admin.get_list_filter
    get_form = model_admin.get_form
    get_inline_instances = model_admin.get_inline_instances

    model_admin.get_queryset = lambda request: hide_secret(get_queryset(request))
    model_admin.get_list_filter = lambda request: _wrap_list_filter(model_admin.model, get_list_filter(request))
    model_admin.get_form = lambda request, obj=None, **kw: _scrub_form_class(get_form(request, obj, **kw))
    model_admin.get_inline_instances = lambda request, obj=None: [
        _patch_inline(inline) for inline in get_inline_instances(request, obj)]


def hide_in_admin(site):
    """Call once after admin.autodiscover()."""
    for model_admin in site._registry.values():
        _patch(model_admin)
