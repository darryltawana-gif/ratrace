import json
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponse, Http404
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_POST

from .models import ParkingRow, ParkingSpot
from . import services as sv


def pin_unlock(request):
    error = ''
    next_url = request.GET.get('next') or request.POST.get('next') or '/'
    # only allow local redirects
    if not isinstance(next_url, str) or not next_url.startswith('/') or next_url.startswith('//'):
        next_url = '/'
    if request.method == 'POST':
        pin = (request.POST.get('pin') or '').strip()
        if pin == str(getattr(settings, 'SITE_PIN', '')):
            request.session['site_pin_ok'] = True
            request.session['site_pin_v'] = getattr(settings, 'SITE_PIN_SESSION_VERSION', '')
            return redirect(next_url)
        error = 'Wrong PIN. Please try again.'
    return render(request, 'pin_unlock.html', {'error': error, 'next': next_url})


def home(request):
    sv.ensure_parking_seeded()
    state = sv.parking_state()
    return render(request, 'home.html', {
        'state': state,
        'center': sv.SAM_LEVY_CENTER,
    })


def parking_live(request):
    sv.ensure_parking_seeded()
    state = sv.parking_state()
    return render(request, 'parking_live.html', {
        'state_json': json.dumps(state),
        'center_json': json.dumps(sv.SAM_LEVY_CENTER),
        'is_admin': bool(request.user.is_authenticated and request.user.is_staff),
    })


def parking_state_api(request):
    return JsonResponse(sv.parking_state())


@staff_member_required
@require_POST
def parking_toggle_spot(request, spot_id):
    spot = sv.set_spot_taken(spot_id, request.POST.get('taken') == '1')
    if not spot:
        return JsonResponse({'error': 'not found'}, status=404)
    state = sv.parking_state()
    # broadcast to live viewers
    sv.broadcast('parking_live', {'type': 'parking_state', 'state': state})
    return JsonResponse({'ok': True, 'spot_id': spot.id, 'is_taken': spot.is_taken, 'state': state})


@require_POST
def parking_presence(request):
    """A driver's browser reports GPS position (opt-in)."""
    try:
        data = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except Exception:
        data = request.POST
    session_key = request.session.session_key
    if not session_key:
        request.session.create()
        session_key = request.session.session_key
    action = data.get('action', 'update')
    if action == 'leave':
        sv.remove_driver_presence(session_key)
        sv.broadcast('parking_live', {'type': 'driver_left', 'session_key': session_key})
        return JsonResponse({'ok': True})

    is_car = str(data.get('is_car', '1')).lower() in ('1', 'true', 'yes', 'on')
    if not is_car:
        sv.remove_driver_presence(session_key)
        sv.broadcast('parking_live', {'type': 'driver_left', 'session_key': session_key})
        return JsonResponse({'ok': True, 'ignored': 'not_in_car'})

    try:
        lat = float(data.get('lat'))
        lng = float(data.get('lng'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'bad coords'}, status=400)
    # basic sanity check around Harare/Sam Levy
    if not (-18.0 < lat < -17.5 and 30.8 < lng < 31.4):
        return JsonResponse({'error': 'coords outside area'}, status=400)

    heading = data.get('heading')
    try:
        heading = float(heading) if heading is not None and heading != '' else None
    except (TypeError, ValueError):
        heading = None
    label = (data.get('label') or 'Driver')[:40]
    sv.touch_driver_presence(session_key, lat, lng, heading=heading, is_car=is_car, label=label)
    drivers = sv.active_driver_presences()
    nearest = sv.nearest_free_spot(lat, lng)
    sv.broadcast('parking_live', {
        'type': 'driver_presence',
        'drivers': drivers,
        'session_key': session_key,
    })
    return JsonResponse({'ok': True, 'drivers': drivers, 'nearest_free': nearest, 'session_key': session_key})


def parking_presence_api(request):
    return JsonResponse({'drivers': sv.active_driver_presences()})


# ------------------------------ PWA ------------------------------

@cache_control(max_age=86400)
def manifest(request):
    return JsonResponse({
        "name": "Sam Levy's Village Parking",
        "short_name": "SLV Parking",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#16a34a",
        "theme_color": "#16a34a",
        "description": "Live parking availability at Sam Levy's Village.",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    })


@cache_control(max_age=86400)
def sw_js(request):
    js = r"""
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
"""
    return HttpResponse(js, content_type="application/javascript")


@cache_control(max_age=86400)
def icon_png(request, size):
    if size not in (192, 512):
        raise Http404()
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise Http404()
    # Green icon with a bold white "P" for parking
    img = Image.new("RGBA", (size, size), (22, 163, 74, 255))
    draw = ImageDraw.Draw(img)
    margin = size // 10
    # subtle inner plate
    draw.rounded_rectangle([margin, margin, size - margin, size - margin], radius=size // 5,
                           fill=(21, 128, 61, 255), outline=(255, 255, 255, 230), width=max(3, size // 32))
    text = "P"
    font_size = int(size * 0.56)
    font = None
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"):
        try:
            font = ImageFont.truetype(name, font_size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (size - tw) / 2 - bbox[0]
    y = (size - th) / 2 - bbox[1] - size * 0.02
    # soft shadow
    draw.text((x + size * 0.01, y + size * 0.015), text, fill=(0, 0, 0, 60), font=font)
    draw.text((x, y), text, fill=(255, 255, 255, 255), font=font)
    from io import BytesIO
    buf = BytesIO()
    img.save(buf, format="PNG")
    return HttpResponse(buf.getvalue(), content_type="image/png")
