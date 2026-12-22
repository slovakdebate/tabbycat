from django.urls import path

from notifications.compass_views import CompassPushView
from results.compass_views import CompassDebatesView, CompassDrawView

from . import views

urlpatterns = [
    path('<slug:url_key>/',
        views.PersonIndexView.as_view(),
        name='privateurls-person-index'),
    path('<slug:url_key>/debates.json',
        CompassDebatesView.as_view(),
        name='privateurls-compass-debates'),
    path('<slug:url_key>/push.json',
        CompassPushView.as_view(),
        name='privateurls-compass-push'),
    path('<slug:url_key>/draw/<int:round_seq>.json',
        CompassDrawView.as_view(),
        name='privateurls-compass-draw'),
]
