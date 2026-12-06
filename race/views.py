import json
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.http import JsonResponse, HttpResponse, Http404
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_POST

from .forms import (SignupForm, CandidateProfileForm, StudentVoiceForm, LoginForm, CandidateAccountForm)
from .models import (CandidateProfile, StudentProfile, StreetMessage, StreetReaction,
                     StudentVoice, PushSubscription, STREET_CHOICES)
from . import services as sv


def _fruit_for(user):
    if not user.is_authenticated:
        return None
    return sv.ensure_student_profile(user)


def home(request):
    zinasu = CandidateProfile.objects.filter(side='zinasu', active=True).order_by('position', 'display_name')
    zicosu = CandidateProfile.objects.filter(side='zicosu', active=True).order_by('position', 'display_name')
    my_candidate = None
    my_student = None
    if request.user.is_authenticated:
        my_candidate = sv.candidate_for(request.user)
        my_student = sv.ensure_student_profile(request.user)
    return render(request, 'home.html', {
        'zinasu': zinasu,
        'zicosu': zicosu,
        'my_candidate': my_candidate,
        'my_student': my_student,
    })


def signup(request):
    if request.user.is_authenticated:
        return redirect('home')
    form = SignupForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        user = User.objects.create_user(username=cd['username'], password=cd['password'])
        # keep existing profile linkage behavior
        profile = sv.get_profile(user)
        email = sv.normalize_email(cd.get('email'))
        phone = (cd.get('phone') or '').strip()
        profile.email = email
        profile.phone = phone
        profile.save(update_fields=['email', 'phone'])
        device = request.COOKIES.get('rr_device') or uuid.uuid4().hex
        sv.link_account(profile, email=email, phone=phone, device=device)
        login(request, user)
        sp = sv.ensure_student_profile(user)
        messages.success(request, f"Welcome! Your anonymous student name is {sp.fruit_name}.")
        response = redirect('home')
        response.set_cookie('rr_device', device, max_age=2 * 365 * 24 * 60 * 60,
                            httponly=True, samesite='Lax', secure=not settings.DEBUG)
        return response
    return render(request, 'registration/signup.html', {'form': form})


def candidate_setup(request):
    side = request.GET.get('side') or request.POST.get('side') or ''
    existing = sv.candidate_for(request.user) if request.user.is_authenticated else None
    instance = existing
    initial = {}
    if not instance and side in ('zinasu', 'zicosu'):
        initial['side'] = side
    form = CandidateProfileForm(request.POST or None, request.FILES or None, instance=instance, initial=initial)
    account_form = CandidateAccountForm(request.POST or None) if not request.user.is_authenticated else None

    if request.method == 'POST' and form.is_valid() and (account_form is None or account_form.is_valid()):
        device = request.COOKIES.get('rr_device') or uuid.uuid4().hex
        if request.user.is_authenticated:
            user = request.user
        else:
            cd = account_form.cleaned_data
            user = User.objects.create_user(username=cd['username'], password=cd['password'])
            profile = sv.get_profile(user)
            sv.link_account(profile, device=device)
            login(request, user)
        sv.ensure_student_profile(user)
        cand = form.save(commit=False)
        cand.user = user
        cand.active = True
        cand.save()
        messages.success(request, 'Your candidate profile has been saved.')
        response = redirect('candidate_public', cand.id)
        if account_form is not None:
            response.set_cookie('rr_device', device, max_age=2 * 365 * 24 * 60 * 60,
                                httponly=True, samesite='Lax', secure=not settings.DEBUG)
        return response
    return render(request, 'candidate_setup.html', {
        'form': form,
        'candidate': existing,
        'account_form': account_form,
    })


def candidate_public(request, candidate_id):
    cand = get_object_or_404(CandidateProfile, pk=candidate_id, active=True)
    mine = request.user.is_authenticated and cand.user_id == request.user.id
    return render(request, 'candidate_public.html', {'cand': cand, 'mine': mine})


def candidate_directory(request, side):
    if side not in ('zinasu', 'zicosu'):
        raise Http404()
    candidates = CandidateProfile.objects.filter(side=side, active=True).order_by('position', 'display_name')
    side_label = 'ZINASU' if side == 'zinasu' else 'ZICOSU'
    other_side = 'zicosu' if side == 'zinasu' else 'zinasu'
    other_label = 'ZICOSU' if side == 'zinasu' else 'ZINASU'
    return render(request, 'candidate_directory.html', {
        'side': side,
        'side_label': side_label,
        'other_side': other_side,
        'other_label': other_label,
        'candidates': candidates,
    })


@login_required
@require_POST
def candidate_delete(request):
    cand = sv.candidate_for(request.user)
    if cand:
        cand.delete()
        messages.info(request, 'Your candidate profile was removed.')
    return redirect('home')


def community(request):
    counts = {
        'zinasu': CandidateProfile.objects.filter(side='zinasu', active=True).count(),
        'zicosu': CandidateProfile.objects.filter(side='zicosu', active=True).count(),
    }
    return render(request, 'community.html', {'counts': counts})


def street_room(request, street):
    if street not in ('zinasu', 'zicosu'):
        raise Http404()
    if request.user.is_authenticated:
        sv.touch_street_presence(request.user, street)
    candidates = sv.street_candidates(street)
    msgs = sv.street_messages(street)
    my_student = _fruit_for(request.user) if request.user.is_authenticated else None
    my_candidate = sv.candidate_for(request.user) if request.user.is_authenticated else None
    street_label = 'ZINASU' if street == 'zinasu' else 'ZICOSU'
    # pre-serialize
    msg_data = [sv.serialize_street_message(m, request.user) for m in msgs]

    return render(request, 'street_room.html', {
        'street': street,
        'street_label': street_label,
        'candidates': candidates,
        'messages_json': json.dumps(msg_data),
        'online_json': json.dumps(sv.street_presence_payload(street)),
        'my_student': my_student,
        'my_candidate': my_candidate,
    })


@login_required
@require_POST
def street_heartbeat(request, street):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    sv.touch_street_presence(request.user, street)
    online = sv.street_presence_payload(street)
    sv.broadcast(f'street_{street}', {'type': 'street_presence', 'online': online})
    return JsonResponse({'ok': True, 'online': online})


def street_presence_api(request, street):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    return JsonResponse({'online': sv.street_presence_payload(street)})


@login_required
@require_POST
def street_send(request, street):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    text = (request.POST.get('text') or '').strip()
    if not text:
        return JsonResponse({'error': 'empty'}, status=400)
    text = text[:1000]
    sp = sv.ensure_student_profile(request.user)
    cand = sv.candidate_for(request.user)
    # label: show candidate name+position if they are a candidate in this street, else fruit name
    if cand and cand.side == street:
        label = f"{cand.display_name} ({cand.position})"
    elif cand:
        label = f"{cand.display_name} ({cand.position})"
    else:
        label = sp.fruit_name
    reply = None
    reply_id = request.POST.get('reply_to')
    if reply_id:
        try:
            reply = StreetMessage.objects.filter(pk=int(reply_id), street=street).first()
        except (TypeError, ValueError):
            reply = None
    msg = StreetMessage.objects.create(
        street=street, sender=request.user, sender_label=label, text=text, reply_to=reply)
    payload = sv.serialize_street_message(msg, request.user)
    sv.broadcast(f'street_{street}', {'type': 'street_message', 'message': payload})
    return JsonResponse({'ok': True, 'message': payload})


@login_required
@require_POST
def street_delete(request, street, message_id):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    msg = get_object_or_404(StreetMessage, pk=message_id, street=street)
    if msg.sender_id != request.user.id:
        return JsonResponse({'error': 'You can only delete your own messages.'}, status=403)
    msg_id = msg.id
    msg.delete()
    sv.broadcast(f'street_{street}', {'type': 'street_message_deleted', 'id': msg_id})
    return JsonResponse({'ok': True, 'id': msg_id})


@login_required
def street_messages_api(request, street):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    after = request.GET.get('after')
    qs = (StreetMessage.objects.filter(street=street)
          .select_related('sender', 'talk_to_candidate', 'reply_to')
          .order_by('created', 'id'))
    if after:
        try:
            qs = qs.filter(id__gt=int(after))
        except ValueError:
            pass
    msgs = list(qs[:200])
    # prefetch reactions
    data = []
    for m in msgs:
        data.append(sv.serialize_street_message(m, request.user))
    # Clients ask us which message ids they still hold. Anything missing was
    # deleted by its author, so connected pages can drop it even if they missed
    # the websocket event.
    deleted_ids = []
    ids_param = request.GET.get('ids')
    if ids_param:
        try:
            known = [int(x) for x in ids_param.split(',') if x.strip()][:300]
        except ValueError:
            known = []
        if known:
            still_there = set(StreetMessage.objects.filter(street=street, id__in=known)
                              .values_list('id', flat=True))
            deleted_ids = [i for i in known if i not in still_there]
    return JsonResponse({'messages': data, 'deleted_ids': deleted_ids})


@login_required
@require_POST
def street_react(request, street):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    msg_id = request.POST.get('message_id')
    emoji = (request.POST.get('emoji') or '').strip()[:16]
    allowed = {'👍', '❤️', '😂', '🔥', '👏', '😮'}
    if emoji not in allowed:
        return JsonResponse({'error': 'bad emoji'}, status=400)
    msg = get_object_or_404(StreetMessage, pk=msg_id, street=street)
    existing = StreetReaction.objects.filter(message=msg, user=request.user, emoji=emoji).first()
    if existing:
        existing.delete()
        action = 'removed'
    else:
        StreetReaction.objects.create(message=msg, user=request.user, emoji=emoji)
        action = 'added'
    # broadcast updated reactions
    # build reaction summary
    reactions = {}
    for r in msg.reactions.all():
        reactions.setdefault(r.emoji, set()).add(r.user_id)
    summary = [{'emoji': e, 'count': len(uids), 'user_ids': list(uids)} for e, uids in reactions.items()]
    sv.broadcast(f'street_{street}', {'type': 'street_reaction', 'message_id': msg.id, 'reactions': summary})
    return JsonResponse({'ok': True, 'action': action, 'reactions': summary})


@login_required
@require_POST
def street_talk(request, street, candidate_id):
    if street not in ('zinasu', 'zicosu'):
        return JsonResponse({'error': 'bad street'}, status=404)
    cand = get_object_or_404(CandidateProfile, pk=candidate_id, side=street, active=True)
    sp = sv.ensure_student_profile(request.user)
    label = sp.fruit_name
    text = f"📣 {label} wants to talk to {cand.display_name} ({cand.position}). Everyone, {cand.display_name} is now the person to talk to!"
    msg = StreetMessage.objects.create(
        street=street, sender=request.user, sender_label=label,
        text=text, is_system=True, talk_to_candidate=cand)
    payload = sv.serialize_street_message(msg, request.user)
    sv.broadcast(f'street_{street}', {'type': 'street_message', 'message': payload})
    # Wake up every open page on the platform (not just this street) so nobody
    # misses the request, and vibrate their phone where the browser allows it.
    sv.broadcast('lobby', {
        'type': 'community_alert',
        'title': f'📣 {label} wants to talk to {cand.display_name}',
        'body': (f'{cand.display_name} ({cand.position}) is now the person to talk to '
                 f'in {"ZINASU" if street == "zinasu" else "ZICOSU"} Street.'),
        'url': f'/community/{street}/',
        'tag': f'talk-{street}-{cand.id}',
    })
    # push notification to everyone signed in
    sv.push_talk_request(street, cand, label)
    return JsonResponse({'ok': True, 'message': payload})


def student_voice(request):
    # Only students may post a voice. A candidate can read the page but not
    # submit, so the student voice stays a students-only space.
    my_candidate = sv.candidate_for(request.user) if request.user.is_authenticated else None
    is_candidate = my_candidate is not None
    form = None
    if not is_candidate:
        form = StudentVoiceForm(request.POST or None)
        if request.user.is_authenticated:
            sp = sv.ensure_student_profile(request.user)
            form.fields['student_name'].initial = sp.fruit_name
    if request.method == 'POST':
        if is_candidate:
            messages.error(request, 'Only students can post a voice. Candidates can read what students are saying.')
            return redirect('student_voice')
        if form is not None and form.is_valid():
            voice = form.save(commit=False)
            if request.user.is_authenticated:
                voice.user = request.user
                if not voice.student_name:
                    voice.student_name = sv.ensure_student_profile(request.user).fruit_name
            voice.save()
            messages.success(request, 'Thank you! Your voice has been heard.')
            return redirect('student_voice')
    voices = StudentVoice.objects.select_related('user').all()[:100]
    return render(request, 'student_voice.html', {
        'form': form, 'voices': voices,
        'is_candidate': is_candidate, 'my_candidate': my_candidate,
    })


@login_required
@require_POST
def student_voice_delete(request, voice_id):
    voice = get_object_or_404(StudentVoice, pk=voice_id)
    if voice.user_id != request.user.id:
        messages.error(request, 'You can only delete your own voice.')
        return redirect('student_voice')
    voice.delete()
    messages.success(request, 'Your voice was deleted.')
    return redirect('student_voice')


# ------------------------------ Push / PWA ------------------------------

@require_POST
@login_required
def push_subscribe(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)
    if not data.get("endpoint") or not data.get("keys", {}).get("p256dh"):
        return JsonResponse({"error": "incomplete subscription"}, status=400)
    PushSubscription.objects.update_or_create(
        endpoint=data["endpoint"],
        defaults={"user": request.user,
                  "p256dh": data["keys"]["p256dh"],
                  "auth": data["keys"].get("auth", ""),
                  "user_agent": request.META.get("HTTP_USER_AGENT", "")[:300]})
    return JsonResponse({"ok": True})


@require_POST
@login_required
def push_test(request):
    """Send one test notification to the current user's subscriptions."""
    count = sv.push_to_users([request.user.id], {
        "title": "🔔 Alerts are on!",
        "body": "You will be notified when a student wants to talk to a candidate.",
        "url": "/", "tag": "test",
    })
    if count:
        return JsonResponse({"ok": True, "sent": count})
    return JsonResponse({"ok": False, "sent": 0, "reason": "no subscription"})


@cache_control(max_age=0, must_revalidate=True)
def manifest(request):
    # The ?v= on the icon URLs lets phones pick up the new ELS artwork instead
    # of the old Rat Race "R" icon they may have cached from an earlier install.
    return JsonResponse({
        "id": "/",
        "name": "Election Street",
        "short_name": "Election Street",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f5f7fb",
        "theme_color": "#0b1f4b",
        "description": "Election Street - meet candidates, talk to them, and share your voice.",
        "icons": [
            {"src": "/icon-192.png?v=3", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png?v=3", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    })


@cache_control(max_age=86400)
def sw_js(request):
    js = r"""
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });

self.addEventListener('push', function (e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) {}
  var title = d.title || 'SRC Election Street';
  var body = d.body || 'You have a new update.';
  var url = d.url || '/';
  var opts = {
    body: body, icon: '/icon-192.png?v=3', badge: '/icon-192.png?v=3',
    data: {url: url}, tag: d.tag || 'els',
    renotify: true, requireInteraction: !!d.sticky,
    vibrate: [200, 100, 200]
  };
  e.waitUntil(self.registration.showNotification(title, opts));
});

self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(function (list) {
    for (var i = 0; i < list.length; i++) {
      if ('focus' in list[i]) { list[i].navigate(url); return list[i].focus(); }
    }
    if (clients.openWindow) return clients.openWindow(url);
  }));
});
"""
    return HttpResponse(js, content_type="application/javascript")


@cache_control(max_age=86400)
def icon_png(request, size):
    if size not in (32, 180, 192, 512):
        raise Http404()
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise Http404()
    img = Image.new("RGBA", (size, size), (11, 31, 75, 255))
    draw = ImageDraw.Draw(img)
    margin = size // 8
    draw.rounded_rectangle([margin, margin, size - margin, size - margin],
                           radius=size // 6, outline=(255, 255, 255, 255),
                           width=max(2, size // 40))
    text = "ELS"
    font_size = int(size * 0.34)
    font = None
    # DejaVu is normally present on the Render/Linux image; Arial and the
    # bundled Pillow font are fallbacks so the icon never renders blank.
    for path in (
        "DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "arialbd.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ):
        try:
            font = ImageFont.truetype(path, font_size)
            break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default(font_size)
        except TypeError:      # very old Pillow
            font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]),
              text, fill=(255, 255, 255, 255), font=font)
    from io import BytesIO
    buf = BytesIO()
    img.save(buf, format="PNG")
    return HttpResponse(buf.getvalue(), content_type="image/png")

