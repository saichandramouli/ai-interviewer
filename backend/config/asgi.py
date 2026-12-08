import logging
import os
import re
from urllib.parse import urlparse

import django
from django.conf import settings
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
import interviews.routing

logger = logging.getLogger(__name__)

_MEETSTREAM_CONTROL_PATH_RE = re.compile(
    r'^/?meetstream/control/[0-9a-f-]+/[A-Za-z0-9_-]+/?$'
)


def get_ws_allowed_origins():
    """
    Builds an explicit, non-wildcard WebSocket origin allowlist from
    settings.WS_ALLOWED_ORIGINS and the configured PUBLIC_BASE_URL (if any).
    """
    origins = []
    for raw in getattr(settings, 'WS_ALLOWED_ORIGINS', []):
        clean = (raw or '').strip().rstrip('/')
        if clean and '*' not in clean and clean not in origins:
            origins.append(clean)

    public_base = (os.getenv('PUBLIC_BASE_URL', '') or getattr(settings, 'PUBLIC_BASE_URL', '') or '').strip()
    if public_base:
        parsed = urlparse(public_base)
        if parsed.scheme in ('http', 'https') and parsed.netloc and '*' not in parsed.netloc:
            public_origin = f"{parsed.scheme}://{parsed.netloc}"
            if public_origin not in origins:
                origins.append(public_origin)

    return origins


class MeetStreamOriginValidator:
    """
    Enforces strict OriginValidator checks whenever a WebSocket client sends an
    Origin header, and permits missing Origin headers ONLY for non-browser
    server-to-server clients on the token-authenticated MeetStream control path
    when MEETSTREAM_WS_ALLOW_MISSING_ORIGIN is enabled.
    """

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'websocket':
            return await self.application(scope, receive, send)

        has_origin = any(name == b'origin' for name, _ in scope.get('headers', []))
        if not has_origin:
            allow_missing = bool(getattr(settings, 'MEETSTREAM_WS_ALLOW_MISSING_ORIGIN', True))
            path = scope.get('path', '') or ''
            if allow_missing and _MEETSTREAM_CONTROL_PATH_RE.match(path):
                logger.debug(
                    "Allowing non-browser WebSocket without Origin header on token-authenticated control path."
                )
                return await self.application(scope, receive, send)

        validator = OriginValidator(self.application, get_ws_allowed_origins())
        return await validator(scope, receive, send)


application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": MeetStreamOriginValidator(
        URLRouter(
            interviews.routing.websocket_urlpatterns
        )
    ),
})
