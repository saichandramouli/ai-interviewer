from django.urls import re_path
from interviews.consumers import MeetStreamControlConsumer

websocket_urlpatterns = [
    re_path(
        r'^/?meetstream/control/(?P<interview_id>[0-9a-f-]+)/(?P<token>[A-Za-z0-9_-]+)/?$',
        MeetStreamControlConsumer.as_asgi(),
    ),
]
