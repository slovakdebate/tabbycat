from django.urls import path

from results.compass_views import CompassDebatesView

from . import views

urlpatterns = [
    path('<slug:url_key>/',
        views.PersonIndexView.as_view(),
        name='privateurls-person-index'),
    path('<slug:url_key>/debates.json',
        CompassDebatesView.as_view(),
        name='privateurls-compass-debates'),
]
