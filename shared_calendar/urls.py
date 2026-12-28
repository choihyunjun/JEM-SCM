from django.urls import path

from . import api, updates

app_name = 'shared_calendar'

urlpatterns = [
    path('login/', api.login, name='login'),
    path('logout/', api.logout, name='logout'),
    path('state/', api.state, name='state'),
    path('people/', api.people, name='people'),
    path('calendars/', api.calendar_create, name='calendar_create'),
    path('calendars/<int:pk>/', api.calendar_update, name='calendar_update'),
    path('calendars/<int:pk>/delete/', api.calendar_delete, name='calendar_delete'),
    path('calendars/<int:pk>/leave/', api.calendar_leave, name='calendar_leave'),
    path('events/', api.event_create, name='event_create'),
    path('events/<int:pk>/', api.event_update, name='event_update'),
    path('events/<int:pk>/delete/', api.event_delete, name='event_delete'),
    path('update/', updates.latest, name='update_latest'),
    path('update/download/', updates.download, name='update_download'),
]
