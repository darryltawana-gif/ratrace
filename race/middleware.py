from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse


class SitePinMiddleware:
    """Require a site PIN before allowing access to the platform."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        pin_required = getattr(settings, 'SITE_PIN', '')
        if not pin_required:
            return self.get_response(request)

        path = request.path or '/'
        allowed_prefixes = ('/pin/', '/icon-', '/manifest.json', '/sw.js', '/static/', '/admin/login/')
        if path.startswith(allowed_prefixes):
            return self.get_response(request)

        if request.session.get('site_pin_ok') is True and request.session.get('site_pin_v') == getattr(settings, 'SITE_PIN_SESSION_VERSION', ''):
            return self.get_response(request)

        unlock_url = reverse('pin_unlock')
        if path == unlock_url:
            return self.get_response(request)

        next_url = request.get_full_path()
        return redirect(f"{unlock_url}?next={next_url}")
