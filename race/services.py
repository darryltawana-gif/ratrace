import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.utils import timezone

from .models import (Race, RaceItem, Participant, Profile, ChatRoom, ChatMessage,
                     Post, Circle, CircleMember, CircleMessage, CircleReaction,
                     PushSubscription, AccountGroup, AccountIdentity, QualitySession,
                     MAX_SELLERS, RACE_MINUTES, CIRCLE_TOPICS, CIRCLE_TOPIC_KEYS,
                     CIRCLE_REACTIONS, CIRCLE_REACTION_SET)

log = logging.getLogger(__name__)
MAX_DISCOUNT = 50
QUALITY_SECONDS = getattr(settings, "QUALITY_SECONDS", 48 * 60)
# A customer heartbeat is considered live for this many seconds. Short enough
# that a closed tab stops showing as "viewing now" even without a clean close.
PRESENCE_TTL = getattr(settings, "PRESENCE_TTL", 15)


def ice_servers():
    """The ICE server list handed to the browser for WebRTC.

    STUN is enough on many home networks but fails on mobile data. TURN is
    configured with environment variables so real credentials are never
    committed to the repository.
    """
    servers = [{"urls": url} for url in getattr(settings, "STUN_URLS", [])]
    turn_urls = getattr(settings, "TURN_URLS", [])
    if turn_urls:
        server = {"urls": turn_urls}
        username = getattr(settings, "TURN_USERNAME", "")
        credential = getattr(settings, "TURN_CREDENTIAL", "")
        if username:
            server["username"] = username
        if credential:
            server["credential"] = credential
        servers.append(server)
    if not servers:
        servers = [{"urls": "stun:stun.l.google.com:19302"}]
    return servers


def broadcast(group, payload):
    async_to_sync(get_channel_layer().group_send)(group, {"type": "relay", "payload": payload})


def get_profile(user):
    return Profile.objects.get_or_create(user=user)[0]


# ------------------------------- Account linking -------------------------------

def normalize_email(value):
    return (value or "").strip().lower()


def normalize_phone(value):
    """Keep a comparable phone form: +263771234567 and 0771234567 differ,
    but spaces, dashes and brackets are ignored."""
    raw = (value or "").strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    return re.sub(r"[^\d+]", "", raw)


def link_account(profile, email="", phone="", device=""):
    """Put this profile in the shared group of the same email/phone/device.

    The function never merges people just because they share a username; only
    contact details or the same sign-up browser create a link.
    """
    pairs = []
    email = normalize_email(email)
    phone = normalize_phone(phone)
    device = (device or "").strip()
    if email:
        pairs.append(("email", email))
    if phone:
        pairs.append(("phone", phone))
    if device:
        pairs.append(("device", device))

    groups = []
    if profile.account_group_id:
        groups.append(profile.account_group)
    for kind, value in pairs:
        ident = AccountIdentity.objects.select_related("group").filter(kind=kind, value=value).first()
        if ident:
            groups.append(ident.group)

    if groups:
        group = groups[0]
    else:
        group = AccountGroup.objects.create(label=profile.user.username)

    # If the clues point at several groups, merge them into one.
    for other in {g.pk: g for g in groups}.values():
        if other.pk == group.pk:
            continue
        Profile.objects.filter(account_group=other).update(account_group=group)
        AccountIdentity.objects.filter(group=other).update(group=group)
        AccountGroup.objects.filter(pk=other.pk).delete()

    if profile.account_group_id != group.pk:
        profile.account_group = group
        profile.save(update_fields=["account_group"])

    for kind, value in pairs:
        identity, created = AccountIdentity.objects.get_or_create(
            kind=kind, value=value, defaults={"group": group})
        if not created and identity.group_id != group.pk:
            identity.group = group
            identity.save(update_fields=["group"])
    return group


def display_name(user, race):
    """The name a seller uses in a race (falls back to the username)."""
    p = Participant.objects.filter(race=race, seller=user).order_by("-id").first()
    return p.display_name if p else user.username


def lobby_race(r):
    # No customer location here: this payload is visible to everyone on the site.
    items = [{"id": i.id, "product": i.product, "budget": str(i.budget),
              "quantity": i.quantity} for i in r.items.all()]
    if not items and r.product:
        items = [{"id": 0, "product": r.product, "budget": str(r.budget), "quantity": 1}]
    return {"id": r.id, "product": r.product, "budget": str(r.budget),
            "items": items, "item_count": len(items),
            "started_at": r.started_at.isoformat(), "expires_at": r.expires_at.isoformat(),
            "slots_left": MAX_SELLERS - r.participants.filter(active=True).count()}


def live_races():
    expire_races()
    return Race.objects.filter(status="open", expires_at__gt=timezone.now()).order_by("-started_at")


# ------------------------------- Products in a race -------------------------------

def race_items(race):
    """The requested products for a race, with a legacy single-product fallback."""
    items = list(race.items.all())
    if items:
        return [{"id": i.id, "position": i.position, "product": i.product,
                 "budget": str(i.budget), "quantity": i.quantity,
                 "details": i.details} for i in items]
    if race.product:
        return [{"id": 0, "position": 1, "product": race.product,
                 "budget": str(race.budget), "quantity": 1, "details": ""}]
    return []


def primary_item(race):
    item = race.items.first()
    if item:
        return item
    return None


# ------------------------------- Live location & distance -------------------------------

def _valid_coord(lat, lng):
    try:
        lat = float(lat)
        lng = float(lng)
    except (TypeError, ValueError):
        return None, None
    if lat != lat or lng != lng:          # NaN
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None, None
    return lat, lng


def haversine_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres."""
    from math import asin, cos, radians, sin, sqrt
    if None in (lat1, lng1, lat2, lng2):
        return None
    r = 6371000
    p1, p2 = radians(lat1), radians(lat2)
    dp = radians(lat2 - lat1)
    dl = radians(lng2 - lng1)
    a = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    return int(2 * r * asin(sqrt(min(1, max(0, a)))))


def distance_label(metres):
    if metres is None:
        return ""
    if metres < 1000:
        return f"{metres} m"
    return f"{metres / 1000:.1f} km"


def seller_position(profile):
    """The seller's live position, falling back to their shop pin."""
    if profile and profile.latitude is not None and profile.longitude is not None:
        return profile.latitude, profile.longitude, "live"
    if profile and profile.shop_lat is not None and profile.shop_lng is not None:
        return profile.shop_lat, profile.shop_lng, "shop"
    return None, None, ""


def customer_position(race):
    if race.customer_lat is not None and race.customer_lng is not None:
        return race.customer_lat, race.customer_lng
    return None, None


def distance_to_customer(race, profile):
    clat, clng = customer_position(race)
    slat, slng, source = seller_position(profile)
    metres = haversine_m(clat, clng, slat, slng)
    return {"distance_m": metres, "distance": distance_label(metres),
            "distance_source": source}


def update_location(user, race_id, lat, lng):
    """Persist a live browser position and return a broadcast-ready payload.

    A customer's position lives on the race; a seller's latest position lives
    on their profile (so it follows them between races). Only people with
    access to the race may report a position.
    """
    race = Race.objects.filter(pk=race_id).first()
    if not race or not race_access(user, race_id):
        return None
    lat, lng = _valid_coord(lat, lng)
    if lat is None:
        return None
    now = timezone.now()
    profile = get_profile(user)
    profile.latitude, profile.longitude, profile.location_at = lat, lng, now
    profile.save(update_fields=["latitude", "longitude", "location_at"])
    if race.customer_id == user.id:
        race.customer_lat, race.customer_lng = lat, lng
        race.customer_location_at = now
        race.save(update_fields=["customer_lat", "customer_lng", "customer_location_at"])
    return location_payload(race_id)


def location_payload(race_id):
    """Coordinates for the race map: customer plus every active seller."""
    race = Race.objects.filter(pk=race_id).first()
    if not race:
        return None
    clat, clng = customer_position(race)
    sellers = []
    for p in race.participants.filter(active=True).select_related("seller__profile"):
        prof = getattr(p.seller, "profile", None)
        slat, slng, source = seller_position(prof)
        sellers.append({
            "participant_id": p.id, "seller_id": p.seller_id, "name": p.display_name,
            "item_id": p.item_id, "lat": slat, "lng": slng, "source": source,
            "shop_name": getattr(prof, "shop_name", "") or "",
            "shop_location": getattr(prof, "shop_location", "") or "",
            "distance_m": haversine_m(clat, clng, slat, slng),
        })
    return {"type": "location", "race_id": race.id,
            "customer": {"lat": clat, "lng": clng,
                         "at": race.customer_location_at.isoformat() if race.customer_location_at else ""},
            "sellers": sellers}


def clear_location(user, race_id):
    """Stop showing a live position when the user leaves the race map."""
    race = Race.objects.filter(pk=race_id).first()
    if not race:
        return False
    if race.customer_id == user.id:
        race.customer_lat = race.customer_lng = None
        race.customer_location_at = None
        race.save(update_fields=["customer_lat", "customer_lng", "customer_location_at"])
        return True
    return False


def end_message(race):
    if race.status == "won" and race.winner:
        return f"🏆 {race.winner.display_name} won this race!"
    if race.status == "closed":
        return "🚪 The customer closed the race. GAME OVER."
    if race.status == "expired":
        return f"⏰ Time is up. The race expired after {RACE_MINUTES} minutes. GAME OVER."
    return ""


def expire_races():
    for r in list(Race.objects.filter(status="open", expires_at__lte=timezone.now())):
        if Race.objects.filter(pk=r.pk, status="open").update(status="expired"):
            # A proof cannot outlive the race it belongs to.
            end_quality_for_race(r.id)
            broadcast("lobby", {"type": "race_ended", "race_id": r.id,
                                "message": f"Race for “{r.product}” expired."})
            broadcast(f"race_{r.id}", {"type": "race_over",
                                       "message": f"⏰ Time is up. The race expired after {RACE_MINUTES} minutes. GAME OVER."})
            broadcast(f"race_{r.id}", {"type": "quality_over"})


def seconds_left(race_id):
    r = Race.objects.get(pk=race_id)
    return (r.expires_at - timezone.now()).total_seconds() if r.status == "open" else 0


def participant_dict(p, review_badges=None, race=None):
    prof = getattr(p.seller, "profile", None)
    photo = getattr(prof, "photo", None)
    shop_photo = getattr(prof, "shop_photo", None)
    category = getattr(prof, "category_label", "")
    badges = review_badges or []
    now = timezone.now()
    viewing = bool(p.customer_viewing_at and
                  now - p.customer_viewing_at <= timedelta(seconds=PRESENCE_TTL))
    slat, slng, source = seller_position(prof)
    dist = distance_to_customer(race, prof) if race is not None else {}
    item = p.item
    return {"id": p.id, "slot": p.slot, "seller_id": p.seller_id, "name": p.display_name,
            "product": p.product_name, "price": str(p.price), "final_price": str(p.final_price),
            "details": p.details, "image": p.image.url, "video": p.video.url if p.video else "",
            "media_verified": p.media_verified, "category": category,
            "photo": photo.url if photo else "",
            "item_id": p.item_id or 0,
            "item_product": item.product if item else "",
            "shop_name": getattr(prof, "shop_name", "") or "",
            "shop_photo": shop_photo.url if shop_photo else "",
            "shop_location": getattr(prof, "shop_location", "") or "",
            "shop_lat": getattr(prof, "shop_lat", None),
            "shop_lng": getattr(prof, "shop_lng", None),
            "lat": slat, "lng": slng, "location_source": source,
            "distance_m": dist.get("distance_m"), "distance": dist.get("distance", ""),
            "distance_source": dist.get("distance_source", ""),
            "review_badges": badges,
            "review_badges_html": render_to_string(
                "includes/review_badges.html",
                {"badges": badges, "compact": True, "limit": 2}),
            "customer_viewed": bool(p.customer_viewed_at),
            "customer_viewing": viewing,
            "customer_viewed_at": p.customer_viewed_at.isoformat() if p.customer_viewed_at else "",
            "customer_viewing_at": p.customer_viewing_at.isoformat() if p.customer_viewing_at else "",
            "discount": p.discount, "delivery": p.delivery, "promo": p.promo,
            "promo_item": p.promo_item, "progress": p.progress}


def update_customer_presence(user, race_id, participant_ids):
    """Record which seller offers the customer currently has on screen.

    Only the customer who owns the race may report presence. The first time a
    lane is seen we stamp ``customer_viewed_at``; every heartbeat refreshes
    ``customer_viewing_at``. Lanes the customer has scrolled away from lose
    their live stamp immediately, while the short TTL is a safety net for a
    tab that disappears without a clean disconnect.
    """
    race = Race.objects.filter(pk=race_id, customer=user).first()
    if not race:
        return False
    ids = set()
    for raw in participant_ids or []:
        try:
            ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    now = timezone.now()
    for p in race.participants.filter(active=True):
        if p.id in ids:
            update = ["customer_viewing_at"]
            p.customer_viewing_at = now
            if not p.customer_viewed_at:
                p.customer_viewed_at = now
                update.append("customer_viewed_at")
            p.save(update_fields=update)
        elif p.customer_viewing_at:
            p.customer_viewing_at = None
            p.save(update_fields=["customer_viewing_at"])
    return True


def clear_customer_presence(user, race_id):
    """Stop showing the customer as viewing when their race socket closes."""
    race = Race.objects.filter(pk=race_id, customer=user).first()
    if not race:
        return False
    updated = race.participants.filter(
        active=True, customer_viewing_at__isnull=False).update(customer_viewing_at=None)
    return bool(updated)


def presence_payload(race_id):
    """Lightweight presence update for the race socket.

    Sending only the IDs keeps heartbeats from re-rendering every seller lane.
    """
    now = timezone.now()
    ttl = timedelta(seconds=PRESENCE_TTL)
    viewing, viewed = [], []
    for p in Participant.objects.filter(race_id=race_id, active=True):
        if p.customer_viewing_at and now - p.customer_viewing_at <= ttl:
            viewing.append(p.id)
        if p.customer_viewed_at:
            viewed.append(p.id)
    return {"type": "presence", "viewing": viewing, "viewed": viewed}


def race_state(race_id):
    r = Race.objects.get(pk=race_id)
    parts = list(r.participants.filter(active=True)
                 .select_related("seller__profile", "item").order_by("slot"))
    badges_by_seller = {p.user_id: p.review_badges
                        for p in annotated_sellers().filter(user_id__in={x.seller_id for x in parts})}
    clat, clng = customer_position(r)
    items = race_items(r)
    return {"race": {"id": r.id, "product": r.product, "budget": str(r.budget),
                     "location": r.location,
                     "items": items, "item_count": len(items),
                     "customer_lat": clat, "customer_lng": clng,
                     "status": r.status,
                     "started_at": r.started_at.isoformat(), "expires_at": r.expires_at.isoformat(),
                     "winner_id": r.winner_id, "slots_left": MAX_SELLERS - len(parts)},
            "participants": [participant_dict(p, badges_by_seller.get(p.seller_id, []), race=r)
                             for p in parts]}


def next_slot(race):
    used = set(race.participants.filter(active=True).values_list("slot", flat=True))
    return next((s for s in range(1, MAX_SELLERS + 1) if s not in used), None)


@transaction.atomic
def adjust(user, race_id, field, direction, pid=None):
    if direction not in (1, -1):
        return False
    race = Race.objects.get(pk=race_id)
    if not race.is_live:
        return False
    qs = Participant.objects.select_for_update().filter(race=race, seller=user, active=True)
    if pid:
        try:
            qs = qs.filter(pk=pid)
        except (TypeError, ValueError):
            return False
    p = qs.first()
    if not p:
        return False
    if field == "discount":
        p.discount = max(0, min(MAX_DISCOUNT, p.discount + direction))   # 1% per click
    elif field == "delivery":
        p.delivery = direction > 0
    elif field == "promo":
        p.promo = max(0, min(3, p.promo + direction))
        if p.promo == 0:
            p.promo_item = ""
    else:
        return False
    p.save()
    return True


def set_promo_item(user, race_id, text, pid=None):
    race = Race.objects.get(pk=race_id)
    if not race.is_live:
        return False
    qs = Participant.objects.filter(race=race, seller=user, active=True, promo__gt=0)
    if pid:
        try:
            qs = qs.filter(pk=pid)
        except (TypeError, ValueError):
            return False
    updated = qs.update(promo_item=(text or "").strip()[:120])
    return bool(updated)


# ------------------------------- Sellers & reviews -------------------------------

def annotated_sellers():
    """Every signed-up seller, with review counts in one query."""
    return (Profile.objects.filter(role="seller").select_related("user")
            .annotate(
                good_count=Count("user__reviews_received",
                                 filter=Q(user__reviews_received__good_quality=True), distinct=True),
                comfortable_count=Count("user__reviews_received",
                                        filter=Q(user__reviews_received__comfortable=True), distinct=True),
                reliable_count=Count("user__reviews_received",
                                     filter=Q(user__reviews_received__reliable=True), distinct=True),
                fair_count=Count("user__reviews_received",
                                 filter=Q(user__reviews_received__fair_price=True), distinct=True),
                poor_count=Count("user__reviews_received",
                                 filter=Q(user__reviews_received__poor_quality=True), distinct=True),
                unfriendly_count=Count("user__reviews_received",
                                       filter=Q(user__reviews_received__unfriendly=True), distinct=True),
            )
            .order_by("-wins", "user__username"))


def hall_of_fame():
    return [p for p in annotated_sellers() if p.hall_of_fame]


def seller_posts(seller, include_inactive=False):
    qs = Post.objects.filter(seller=seller)
    if not include_inactive:
        qs = qs.filter(active=True)
    return qs


def recent_deals(user, limit=20):
    """Pairs of customer and seller from races that were completed."""
    return (Race.objects.filter(status="won", winner__isnull=False)
            .filter(Q(customer=user) | Q(winner__seller=user))
            .select_related("customer__profile", "winner__seller__profile")
            .order_by("-started_at")[:limit])


def review_for(race, seller):
    return race.reviews.filter(seller=seller).first()


def has_reviewed(race, customer, seller):
    return race.reviews.filter(customer=customer, seller=seller).exists()


# ------------------------------- My Circle -------------------------------

def ensure_circle(customer):
    return Circle.objects.get_or_create(customer=customer)[0]


def is_circle_member(circle, user):
    if circle.customer_id == user.id:
        return True
    return circle.members.filter(seller=user, status="accepted").exists()


def circle_for_seller(user):
    """The circles this seller has been accepted into."""
    return (Circle.objects.filter(members__seller=user, members__status="accepted")
            .select_related("customer__profile").distinct())


def circle_member_dict(m):
    prof = getattr(m.seller, "profile", None)
    photo = getattr(prof, "photo", None)
    return {"user": m.seller, "name": m.seller.username,
            "photo": photo.url if photo else "",
            "category": getattr(prof, "category_label", ""),
            "badge": getattr(prof, "badge", ""),
            "review_badges": getattr(prof, "review_badges", []),
            "status": m.status, "id": m.id}


def pending_requests(user):
    return (CircleMember.objects.filter(seller=user, status="pending")
            .select_related("circle__customer__profile"))


def _group_reactions(rows):
    """Group (emoji, user_id) pairs into the shape the chat renders."""
    order = {emoji: i for i, emoji in enumerate(CIRCLE_REACTIONS)}
    grouped = {}
    for emoji, user_id in rows:
        grouped.setdefault(emoji, []).append(user_id)
    return [{"emoji": emoji, "count": len(users), "users": users}
            for emoji, users in sorted(grouped.items(),
                                       key=lambda item: order.get(item[0], 99))]


def reactions_for(message_id):
    rows = (CircleReaction.objects.filter(message_id=message_id)
            .order_by("created", "id").values_list("emoji", "user_id"))
    return _group_reactions(rows)


def reaction_map_for(message_ids):
    """One query for a whole page of messages, so history stays fast."""
    rows = (CircleReaction.objects.filter(message_id__in=message_ids)
            .order_by("created", "id")
            .values_list("message_id", "emoji", "user_id"))
    grouped = {}
    for message_id, emoji, user_id in rows:
        grouped.setdefault(message_id, []).append((emoji, user_id))
    return {message_id: _group_reactions(pairs)
            for message_id, pairs in grouped.items()}


def circle_message_dict(m, reactions=None):
    if reactions is None:
        reactions = reactions_for(m.id)
    reply_to = None
    if m.reply_to_id:
        original = m.reply_to
        reply_to = {"id": original.id,
                    "sender": original.sender.username if original.sender else "System",
                    "text": original.text[:140]}
    return {"id": m.id, "sender_id": m.sender_id,
            "sender": m.sender.username if m.sender else "System",
            "topic": m.topic, "topic_label": dict(CIRCLE_TOPICS).get(m.topic, "Any other talks"),
            "text": m.text, "created": m.created.isoformat(),
            "reply_to": reply_to, "reactions": reactions}


def circle_history(circle_id, limit=200):
    qs = (CircleMessage.objects.filter(circle_id=circle_id)
          .select_related("sender", "reply_to__sender")
          .order_by("-created", "-id")[:limit])
    messages = list(reversed(list(qs)))
    reaction_map = reaction_map_for([m.id for m in messages])
    return [circle_message_dict(m, reaction_map.get(m.id, [])) for m in messages]


def react_to_circle_message(user, circle_id, message_id, emoji):
    """Toggle one emoji from one member on one message."""
    if emoji not in CIRCLE_REACTION_SET:
        return None
    circle = Circle.objects.filter(pk=circle_id).first()
    if not circle or not is_circle_member(circle, user):
        return None
    message = CircleMessage.objects.filter(pk=message_id, circle=circle).first()
    if not message:
        return None
    existing = CircleReaction.objects.filter(
        message=message, user=user, emoji=emoji).first()
    if existing:
        existing.delete()
    else:
        CircleReaction.objects.create(message=message, user=user, emoji=emoji)
    return {"message_id": message.id, "reactions": reactions_for(message.id)}


def set_circle_topic(user, circle_id, topic):
    """Only the customer may choose the topic, and it stays until changed."""
    if topic not in CIRCLE_TOPIC_KEYS:
        return None
    circle = Circle.objects.filter(pk=circle_id, customer=user).first()
    if not circle:
        return None
    if circle.current_topic != topic:
        circle.current_topic = topic
        circle.save(update_fields=["current_topic"])
    return {"topic": topic, "label": dict(CIRCLE_TOPICS).get(topic, "Any other talks"),
            "by": user.username}


def save_circle_message(user, circle_id, text, topic="", reply_to_id=None):
    circle = Circle.objects.filter(pk=circle_id).first()
    if not circle or not is_circle_member(circle, user):
        return None
    # A topic sent by a seller is deliberately ignored: the customer owns it.
    changed = None
    if user.id == circle.customer_id and topic in CIRCLE_TOPIC_KEYS:
        if topic != circle.current_topic:
            circle.current_topic = topic
            circle.save(update_fields=["current_topic"])
            changed = topic
    used_topic = circle.current_topic if circle.current_topic in CIRCLE_TOPIC_KEYS else "other"
    # Only a message from this same Circle can be quoted as a reply.
    reply_to = None
    if reply_to_id:
        reply_to = CircleMessage.objects.filter(pk=reply_to_id, circle=circle).first()
    m = CircleMessage.objects.create(circle=circle, sender=user, text=text[:1000],
                                     topic=used_topic, reply_to=reply_to)
    return {"message": circle_message_dict(m, []), "topic_changed": changed}


def get_circle(circle_id):
    return Circle.objects.filter(pk=circle_id).first()


def circle_recipient_ids(circle_id, exclude=None):
    ids = list(CircleMember.objects.filter(circle_id=circle_id, status="accepted")
               .values_list("seller_id", flat=True))
    circle = Circle.objects.filter(pk=circle_id).first()
    if circle:
        ids.append(circle.customer_id)
    return [i for i in set(ids) if i != exclude]


# ------------------------------- Quality Proof video -------------------------------

def race_access(user, race_id):
    """Only the customer who owns the race or an active seller in it may watch it."""
    if not getattr(user, "is_authenticated", False):
        return False
    return Race.objects.filter(pk=race_id).filter(
        Q(customer=user) | Q(participants__seller=user, participants__active=True)
    ).exists()


def can_stream_quality(user, race_id):
    """Who may open the Quality Proof signalling socket for a race.

    Whether a proof is actually live is checked separately. Keeping this
    check about *access* means a customer who taps View Quality too early
    gets a friendly explanation instead of a silent disconnect.
    """
    race = Race.objects.filter(pk=race_id).first()
    if not race:
        return False
    if race.customer_id == user.id:
        return True
    return race.participants.filter(seller=user, active=True).exists()


def race_role(user, race_id):
    race = Race.objects.get(pk=race_id)
    return "customer" if race.customer_id == user.id else "seller"


def start_quality_session(user, race_id, connection_id=None):
    """Start or resume the seller's Quality Proof window for this race.

    A seller gets one time window per race (``QUALITY_SECONDS``, 48 minutes
    by default). Inside that window they may stop, fix the camera and start
    again as many times as they need: stopping only pauses the stream, it
    does not burn the window. The window itself always counts from the very
    first start, so refreshing or reconnecting never gives extra time.

    ``connection_id`` identifies the signalling socket that is taking over
    the proof. A late disconnect from an old socket can then be ignored
    instead of pausing a session a newer socket has already resumed.
    """
    race = Race.objects.filter(pk=race_id, status="open", expires_at__gt=timezone.now()).first()
    if not race or not race.participants.filter(seller=user, active=True).exists():
        return None
    now = timezone.now()
    with transaction.atomic():
        session = (QualitySession.objects.select_for_update()
                   .filter(race=race, seller=user).first())
        if session is None:
            return QualitySession.objects.create(
                race=race, seller=user, started_at=now,
                connection_id=connection_id or "")
        # The 48-minute window has run out: it can never be restarted.
        if session.started_at <= now - timedelta(seconds=QUALITY_SECONDS):
            if not session.ended_at:
                session.ended_at = now
                session.connection_id = ""
                session.save(update_fields=["ended_at", "connection_id"])
            return None
        # Stopping the video pauses the session. Starting again inside the
        # same window clears the pause marker so the stream can be shown.
        fields = []
        if session.ended_at:
            session.ended_at = None
            fields.append("ended_at")
        if connection_id is not None and session.connection_id != connection_id:
            session.connection_id = connection_id
            fields.append("connection_id")
        if fields:
            session.save(update_fields=fields)
        return session


def quality_for_race(race_id, seller_id=None):
    """The proof that is live right now (optionally for one seller)."""
    cutoff = timezone.now() - timedelta(seconds=QUALITY_SECONDS)
    qs = QualitySession.objects.filter(
        race_id=race_id, ended_at__isnull=True, started_at__gt=cutoff)
    if seller_id is not None:
        qs = qs.filter(seller_id=seller_id)
    return qs.select_related("seller").order_by("-started_at").first()


def quality_seconds_left(session):
    return session.seconds_left() if session else 0


def quality_session_payload(session):
    """The shape the race page uses to light up the customer's button."""
    if not session:
        return {"active": False}
    return {"active": True, "seller_id": session.seller_id,
            "seller": session.seller.username,
            "seconds": quality_seconds_left(session)}


def quality_seller_name(session_id):
    return (QualitySession.objects.filter(pk=session_id)
            .values_list("seller__username", flat=True).first() or "")


def quality_payload(race_id, seller_id=None):
    return quality_session_payload(quality_for_race(race_id, seller_id))


def end_quality_session(session_id):
    """Pause/close the proof stream. A seller can resume inside the window."""
    QualitySession.objects.filter(pk=session_id, ended_at__isnull=True).update(
        ended_at=timezone.now(), connection_id="")


def release_quality_session(session_id, connection_id):
    """Pause a proof only if this signalling socket still owns it.

    Returns the number of rows changed, so a stale socket that disconnects
    after a newer socket has taken over can stay quiet instead of pausing
    (or announcing) the live proof.
    """
    if not session_id or not connection_id:
        return 0
    return QualitySession.objects.filter(
        pk=session_id, connection_id=connection_id, ended_at__isnull=True
    ).update(ended_at=timezone.now(), connection_id="")


def end_quality_for_race(race_id):
    """Close every proof for a race (used when the race ends)."""
    QualitySession.objects.filter(race_id=race_id, ended_at__isnull=True).update(
        ended_at=timezone.now(), connection_id="")


def end_quality_for_seller(race_id, seller_id):
    """Close one seller's proof (used when they leave the race)."""
    QualitySession.objects.filter(race_id=race_id, seller_id=seller_id,
                                  ended_at__isnull=True).update(
        ended_at=timezone.now(), connection_id="")


# ------------------------------- Private chat -------------------------------

def get_room(race, seller):
    return ChatRoom.objects.get_or_create(race=race, seller=seller, defaults={"customer": race.customer})


def can_chat(user, room_id):
    return ChatRoom.objects.filter(pk=room_id).filter(Q(customer=user) | Q(seller=user)).exists()


def msg_dict(m):
    return {"id": m.id, "sender_id": m.sender_id, "text": m.text,
            "system": m.is_system, "created": m.created.isoformat()}


def chat_history(room_id, limit=200):
    qs = ChatMessage.objects.filter(room_id=room_id).order_by("-created", "-id")[:limit]
    return [msg_dict(m) for m in reversed(list(qs))]


def system_message(room, text):
    m = ChatMessage.objects.create(room=room, sender=None, text=text, is_system=True)
    broadcast(f"chat_{room.id}", {"type": "message", "message": msg_dict(m)})
    return m


def save_message(user, room_id, text):
    room = (ChatRoom.objects.select_related("race")
            .filter(pk=room_id).filter(Q(customer=user) | Q(seller=user)).first())
    if not room:
        return None
    m = ChatMessage.objects.create(room=room, sender=user, text=text)
    to_user = room.seller_id if user.id == room.customer_id else room.customer_id
    return {"message": msg_dict(m), "to_user_id": to_user, "room_url": f"/chat/{room.id}/",
            "from_label": display_name(user, room.race)}
# --------------------- Push notifications (work when the site is closed) ---------------------

_push_pool = ThreadPoolExecutor(max_workers=6)


def push_enabled():
    return bool(getattr(settings, "VAPID_PRIVATE_KEY", "") and getattr(settings, "VAPID_PUBLIC_KEY", ""))


def _send_one(sub, payload, ttl):
    """Runs in a background thread so the website never waits for phones."""
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        log.warning("pywebpush is not installed; push skipped")
        return
    dead = False
    try:
        webpush(
            subscription_info={"endpoint": sub["endpoint"],
                               "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
            data=json.dumps(payload),
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={"sub": "mailto:" + settings.VAPID_ADMIN_EMAIL},
            ttl=ttl,
            headers={"Urgency": "high"},
        )
    except WebPushException as ex:
        status = getattr(getattr(ex, "response", None), "status_code", None)
        if status in (404, 410):
            dead = True          # the phone removed the subscription
        else:
            log.warning("Web push failed (%s): %s", status, ex)
    except Exception:
        log.exception("Web push crashed")
    if dead:
        try:
            PushSubscription.objects.filter(endpoint=sub["endpoint"]).delete()
        finally:
            connection.close()


def _dispatch(subs, payload, ttl):
    if not push_enabled():
        return 0
    n = 0
    for s in subs:
        _push_pool.submit(_send_one, s, payload, ttl)
        n += 1
    return n


def push_to_users(user_ids, payload, ttl=3600):
    try:
        subs = list(PushSubscription.objects.filter(user_id__in=list(user_ids))
                    .values("endpoint", "p256dh", "auth"))
        return _dispatch(subs, payload, ttl)
    except Exception:
        log.exception("push_to_users failed")
        return 0


def push_race_started(race, reopened=False):
    """Alert every seller (and undecided user), except customers, even if their site is closed."""
    try:
        subs = list(PushSubscription.objects.exclude(user=race.customer)
                    .exclude(user__profile__role="customer")
                    .values("endpoint", "p256dh", "auth"))
        items = list(race.items.all())
        if len(items) > 1:
            label = f"{items[0].product} + {len(items) - 1} more"
            budget = sum((i.budget for i in items), 0)
        elif items:
            label, budget = items[0].product, items[0].budget
        else:
            label, budget = race.product, race.budget
        payload = {"title": "🟢 Race re-opened!" if reopened else "🟢 New race started!",
                   "body": f"A customer wants “{label}” (budget {budget}). Tap to enter the race!",
                   "url": f"/race/{race.id}/", "tag": f"race-{race.id}", "sticky": True}
        return _dispatch(subs, payload, RACE_MINUTES * 60)
    except Exception:
        log.exception("push_race_started failed")
        return 0

# ------------------------------- SRC Election Street -------------------------------

import random

def ensure_student_profile(user):
    from .models import StudentProfile, FRUIT_NAMES
    sp = getattr(user, 'student_profile', None)
    if sp:
        return sp
    # assign a unique fruit name
    used = set(StudentProfile.objects.values_list('fruit_name', flat=True))
    available = [n for n in FRUIT_NAMES if n not in used]
    if not available:
        # fallback: Fruit + number
        base = random.choice(FRUIT_NAMES)
        n = StudentProfile.objects.count() + 1
        name = f"{base}{n}"
    else:
        name = random.choice(available)
    sp, _ = StudentProfile.objects.get_or_create(user=user, defaults={'fruit_name': name})
    return sp


def candidate_for(user):
    from .models import CandidateProfile
    return CandidateProfile.objects.filter(user=user, active=True).first()


def street_candidates(street):
    from .models import CandidateProfile
    return CandidateProfile.objects.filter(side=street, active=True).select_related('user')


def street_messages(street, limit=200):
    from .models import StreetMessage
    return list(StreetMessage.objects.filter(street=street)
                .select_related('sender', 'talk_to_candidate', 'reply_to')
                .order_by('-created')[:limit])[::-1]


def serialize_street_message(m, current_user=None):
    reactions = {}
    for r in m.reactions.all():
        reactions.setdefault(r.emoji, []).append(r.user_id)
    reply = None
    if m.reply_to_id:
        quoted = m.reply_to
        reply = {
            'id': quoted.id,
            'sender_label': quoted.sender_label or 'Student',
            'text': quoted.text[:160],
        }
    return {
        'id': m.id,
        'street': m.street,
        'text': m.text,
        'sender_label': m.sender_label or 'Student',
        'is_system': m.is_system,
        'created': m.created.isoformat(),
        'mine': bool(current_user and m.sender_id == current_user.id),
        'talk_to': ({'id': m.talk_to_candidate_id, 'name': m.talk_to_candidate.display_name,
                     'position': m.talk_to_candidate.position} if m.talk_to_candidate_id else None),
        'reply_to': reply,
        'reactions': [{'emoji': e, 'count': len(uids), 'mine': bool(current_user and current_user.id in uids)}
                      for e, uids in reactions.items()],
    }


def push_to_all(payload, ttl=3600, exclude_user_id=None):
    try:
        qs = PushSubscription.objects.all()
        if exclude_user_id:
            qs = qs.exclude(user_id=exclude_user_id)
        subs = list(qs.values('endpoint', 'p256dh', 'auth'))
        return _dispatch(subs, payload, ttl)
    except Exception:
        log.exception('push_to_all failed')
        return 0


def push_talk_request(street, candidate, requester_label):
    payload = {
        'title': '📣 A student wants to talk!',
        'body': f'{requester_label} wants to talk to {candidate.display_name} ({candidate.get_side_display()} - {candidate.position}) on {candidate.get_side_display()} Street.',
        'url': f'/community/{street}/',
        'tag': f'talk-{street}-{candidate.id}',
        'sticky': True,
    }
    return push_to_all(payload, ttl=3600)


# --------------------------- Street online presence ---------------------------

STREET_PRESENCE_TTL = getattr(settings, "STREET_PRESENCE_TTL", 40)


def touch_street_presence(user, street):
    """Mark a signed-in user as online in this street."""
    from .models import StreetPresence
    if not getattr(user, "is_authenticated", False):
        return None
    obj, _created = StreetPresence.objects.update_or_create(
        user=user, street=street, defaults={"last_seen": timezone.now()})
    return obj


def _presence_entry(row):
    user = row.user
    candidate = getattr(user, "candidate_profile", None)
    student = getattr(user, "student_profile", None)
    if candidate and candidate.active:
        return {
            "user_id": user.id,
            "label": f"{candidate.display_name} ({candidate.position})",
            "name": candidate.display_name,
            "position": candidate.position,
            "role": "candidate",
            "candidate_id": candidate.id,
            "side": candidate.side,
        }
    name = student.fruit_name if student else user.username
    return {
        "user_id": user.id,
        "label": name,
        "name": name,
        "position": "",
        "role": "student",
        "candidate_id": None,
        "side": row.street,
    }


def street_presence_payload(street):
    """Everyone seen in this street within the presence window."""
    from .models import StreetPresence
    cutoff = timezone.now() - timedelta(seconds=STREET_PRESENCE_TTL)
    StreetPresence.objects.filter(street=street, last_seen__lt=cutoff).delete()
    rows = (StreetPresence.objects
            .filter(street=street, last_seen__gte=cutoff)
            .select_related("user", "user__candidate_profile", "user__student_profile")
            .order_by("user__candidate_profile__display_name",
                      "user__student_profile__fruit_name", "user__username"))
    entries = []
    for row in rows:
        try:
            entries.append(_presence_entry(row))
        except Exception:
            log.exception("presence entry failed")
    return entries


def street_presence_label(user):
    """Short label used for typing indicators."""
    if not getattr(user, "is_authenticated", False):
        return "Someone"
    candidate = getattr(user, "candidate_profile", None)
    if candidate and candidate.active:
        return f"{candidate.display_name} ({candidate.position})"
    student = getattr(user, "student_profile", None)
    return student.fruit_name if student else user.username

# ------------------------------- Sam Levy's Village Parking -------------------------------

SAM_LEVY_CENTER = {"lat": -17.7596554, "lng": 31.0893415}
DRIVER_PRESENCE_TTL = 45  # seconds

# Exact row data provided by the user (real coordinates).
SAM_LEVY_ROWS = [
    {
        "name": "Row 1", "order": 1, "near_entrance": True,
        "upper_count": 20, "lower_count": 16,
        "corners": [[-17.759467, 31.089437], [-17.759569, 31.089456], [-17.759341, 31.090083], [-17.759427, 31.090093]],
    },
    {
        "name": "Row 2", "order": 2, "near_entrance": False,
        "upper_count": 22, "lower_count": 20,
        "corners": [[-17.759614, 31.089457], [-17.759718, 31.089473], [-17.759473, 31.090114], [-17.759574, 31.090138]],
    },
    {
        "name": "Row 3", "order": 3, "near_entrance": False,
        "upper_count": 25, "lower_count": 22,
        "corners": [[-17.759768, 31.089487], [-17.759850, 31.089486], [-17.759621, 31.090148], [-17.759724, 31.090171]],
    },
    {
        "name": "Row 4", "order": 4, "near_entrance": False,
        "upper_count": 25, "lower_count": 26,
        "corners": [[-17.759898, 31.089492], [-17.760024, 31.089500], [-17.759764, 31.090180], [-17.759851, 31.090205]],
    },
    {
        "name": "Row 5", "order": 5, "near_entrance": False,
        "upper_count": 26, "lower_count": 26,
        "corners": [[-17.760074, 31.089507], [-17.760175, 31.089512], [-17.759912, 31.090217], [-17.760018, 31.090240]],
    },
    {
        "name": "Row 6", "order": 6, "near_entrance": False,
        "upper_count": 22, "lower_count": 25,
        "corners": [[-17.760218, 31.089515], [-17.760344, 31.089530], [-17.760018, 31.090243], [-17.760161, 31.090272]],
    },
    {
        "name": "Row 7", "order": 7, "near_entrance": False,
        "upper_count": 25, "lower_count": 24,
        "corners": [[-17.760395, 31.089534], [-17.760472, 31.089522], [-17.760215, 31.090292], [-17.760316, 31.090301]],
    },
    {
        "name": "Row 8", "order": 8, "near_entrance": False,
        "upper_count": 14, "lower_count": 25,
        "corners": [[-17.760514, 31.089540], [-17.760598, 31.089577], [-17.760336, 31.090349], [-17.760404, 31.090369]],
    },
    {
        # Side row (left side) - 4 corners, 16 spots.
        "name": "Row 9", "order": 9, "near_entrance": False,
        "upper_count": 8, "lower_count": 8,
        "corners": [[-17.760345, 31.089481], [-17.760344, 31.089430], [-17.759832, 31.089382], [-17.759830, 31.089485]],
    },
]


def _dist_m(a, b):
    latm = 111320
    lonm = 111320 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[0] - b[0]) * latm, (a[1] - b[1]) * lonm)


def _cross(o, a, b):
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def normalize_row_corners(corners):
    """Return corners ordered as [NW, SW, SE, NE] (convex, non-crossing).

    This makes the "upper" side the north long edge and the "lower" side the
    south long edge, matching the user's upper/lower spot counts.
    """
    pts = [tuple(map(float, c)) for c in corners]
    if len(pts) != 4:
        return pts
    # convex hull order (all cross products same sign)
    import itertools
    candidates = []
    for perm in itertools.permutations(range(4)):
        if perm[0] != 0:
            continue
        p = [pts[i] for i in perm]
        crosses = [_cross(p[i], p[(i + 1) % 4], p[(i + 2) % 4]) for i in range(4)]
        if all(c > 0 for c in crosses) or all(c < 0 for c in crosses):
            edges = [_dist_m(p[i], p[(i + 1) % 4]) for i in range(4)]
            # want rectangle-like alternating short/long
            if (edges[0] < edges[1] and edges[2] < edges[3]) or (edges[0] > edges[1] and edges[2] > edges[3]):
                candidates.append(p)
    if not candidates:
        return pts
    # pick orientation where first edge is the west short edge going south-ish
    # so order becomes NW, SW, SE, NE.
    def score(p):
        # p0 should be north-west, p1 south-west, p2 south-east, p3 north-east
        s = 0
        s -= (p[0][0])  # want less negative? actually north means larger lat (closer to 0)
        return s
    best = None
    for p in candidates:
        # rotate so index 0 is the northmost-westmost point
        # northmost = max lat
        start = max(range(4), key=lambda i: (p[i][0], -p[i][1]))
        ordered = [p[(start + k) % 4] for k in range(4)]
        # Now ordered[0] is northmost. Check neighbor directions.
        # We want ordered[0]=NW, ordered[1]=SW, ordered[2]=SE, ordered[3]=NE
        # i.e. ordered[1] should be south of ordered[0] (more negative lat)
        # and ordered[3] should be east-ish of ordered[0] or south-east path
        if ordered[1][0] > ordered[0][0] - 0.000001:
            # going north instead of south; reverse
            ordered = [ordered[0]] + list(reversed(ordered[1:]))
        # Now ordered[0]=N-most, ordered[1] goes south, ordered[2] goes east, ordered[3] goes north
        # determine which of 0/1/3 is NW vs NE
        # westmost among top two (0 and 3)
        top_west = ordered[0] if ordered[0][1] <= ordered[3][1] else ordered[3]
        top_east = ordered[3] if ordered[0][1] <= ordered[3][1] else ordered[0]
        bot_west = ordered[1] if ordered[1][1] <= ordered[2][1] else ordered[2]
        bot_east = ordered[2] if ordered[1][1] <= ordered[2][1] else ordered[1]
        # canonical: NW, SW, SE, NE
        best = [top_west, bot_west, bot_east, top_east]
        break
    return best or pts


def _lerp(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def spot_center(corners, side, index, count, upper_count, lower_count):
    """Compute center lat/lng for a spot inside the row rectangle.

    corners must be [NW, SW, SE, NE].
    side is 'upper' (north band) or 'lower' (south band) — opposite
    vertically with a road/walkway between.
    index is 1-based.
    """
    top_west, top_east, bot_west, bot_east = _band(corners, side)
    n = max(count, 1)
    t = (index - 0.5) / n
    mid_west = _lerp(top_west, bot_west, 0.5)
    mid_east = _lerp(top_east, bot_east, 0.5)
    return _lerp(mid_west, mid_east, t)


def _band(corners, side):
    """Return (top_west, top_east, bot_west, bot_east) for a parking side band.

    Spots sit along the two long sides of the row rectangle, one side per
    upper/lower group, with a road/walkway between them. The road touches the
    two short ends of the rectangle.
    """
    nw, sw, se, ne = [tuple(c) for c in corners]
    road_frac = 0.40
    side_frac = (1.0 - road_frac) / 2.0
    # recompute from original band edges for clarity
    if side == 'upper':
        b_top_w, b_top_e = nw, ne
        b_bot_w = _lerp(nw, sw, side_frac)
        b_bot_e = _lerp(ne, se, side_frac)
    else:
        b_top_w = _lerp(nw, sw, side_frac + road_frac)
        b_top_e = _lerp(ne, se, side_frac + road_frac)
        b_bot_w, b_bot_e = sw, se
    # shrink inside the band so each spot is a small portable box
    vpad = 0.22
    t_w = _lerp(b_top_w, b_bot_w, vpad)
    t_e = _lerp(b_top_e, b_bot_e, vpad)
    b_w = _lerp(b_top_w, b_bot_w, 1.0 - vpad)
    b_e = _lerp(b_top_e, b_bot_e, 1.0 - vpad)
    return t_w, t_e, b_w, b_e


def spot_polygon(corners, side, index, count):
    """Return polygon coords for a single spot (small portable box)."""
    top_west, top_east, bot_west, bot_east = _band(corners, side)
    n = max(count, 1)
    t0 = (index - 1) / n
    t1 = index / n
    # gap between spots so each is a distinct portable box
    gap = (t1 - t0) * 0.20
    t0i = t0 + gap
    t1i = t1 - gap
    p1 = _lerp(top_west, top_east, t0i)
    p2 = _lerp(top_west, top_east, t1i)
    p3 = _lerp(bot_west, bot_east, t1i)
    p4 = _lerp(bot_west, bot_east, t0i)
    return [[p1[0], p1[1]], [p2[0], p2[1]], [p3[0], p3[1]], [p4[0], p4[1]]]


def ensure_parking_seeded():
    from .models import ParkingRow, ParkingSpot
    existing = {r.name: r for r in ParkingRow.objects.all()}
    for data in SAM_LEVY_ROWS:
        corners = normalize_row_corners(data["corners"])
        row = existing.get(data["name"])
        if row:
            # keep geometry/counts in sync with configured rows (don't touch taken states)
            changed = False
            if row.corners != corners:
                row.corners = corners; changed = True
            if row.order != data["order"]:
                row.order = data["order"]; changed = True
            if row.near_entrance != data["near_entrance"]:
                row.near_entrance = data["near_entrance"]; changed = True
            if row.upper_count != data["upper_count"] or row.lower_count != data["lower_count"]:
                row.upper_count = data["upper_count"]
                row.lower_count = data["lower_count"]
                changed = True
                # rebuild spots if counts changed
                row.save()
                row.spots.all().delete()
                spots = []
                for i in range(1, data["upper_count"] + 1):
                    spots.append(ParkingSpot(row=row, side="upper", number=i))
                for i in range(1, data["lower_count"] + 1):
                    spots.append(ParkingSpot(row=row, side="lower", number=i))
                ParkingSpot.objects.bulk_create(spots)
                continue
            if changed:
                row.save()
            continue
        row = ParkingRow.objects.create(
            name=data["name"], order=data["order"], near_entrance=data["near_entrance"],
            corners=corners, upper_count=data["upper_count"], lower_count=data["lower_count"])
        spots = []
        for i in range(1, data["upper_count"] + 1):
            spots.append(ParkingSpot(row=row, side="upper", number=i))
        for i in range(1, data["lower_count"] + 1):
            spots.append(ParkingSpot(row=row, side="lower", number=i))
        ParkingSpot.objects.bulk_create(spots)


def parking_state():
    """Full parking state for the live map."""
    from .models import ParkingRow
    ensure_parking_seeded()
    rows = []
    for row in ParkingRow.objects.prefetch_related("spots").all():
        corners = normalize_row_corners(row.corners)
        spot_list = []
        for s in row.spots.all():
            count = row.upper_count if s.side == "upper" else row.lower_count
            center = spot_center(corners, s.side, s.number, count, row.upper_count, row.lower_count)
            poly = spot_polygon(corners, s.side, s.number, count)
            spot_list.append({
                "id": s.id,
                "side": s.side,
                "number": s.number,
                "label": s.label,
                "is_taken": s.is_taken,
                "lat": center[0],
                "lng": center[1],
                "polygon": poly,
            })
        free = sum(1 for s in spot_list if not s["is_taken"])
        rows.append({
            "id": row.id,
            "name": row.name,
            "order": row.order,
            "near_entrance": row.near_entrance,
            "corners": corners,
            "upper_count": row.upper_count,
            "lower_count": row.lower_count,
            "total": len(spot_list),
            "free": free,
            "taken": len(spot_list) - free,
            "spots": spot_list,
        })
    total = sum(r["total"] for r in rows)
    free = sum(r["free"] for r in rows)
    return {
        "center": SAM_LEVY_CENTER,
        "rows": rows,
        "total": total,
        "free": free,
        "taken": total - free,
    }


def set_spot_taken(spot_id, is_taken):
    from .models import ParkingSpot
    spot = ParkingSpot.objects.select_related("row").filter(pk=spot_id).first()
    if not spot:
        return None
    spot.is_taken = bool(is_taken)
    spot.save(update_fields=["is_taken", "updated_at"])
    return spot


def touch_driver_presence(session_key, lat, lng, heading=None, is_car=True, label=""):
    from .models import DriverPresence
    if not session_key:
        return None
    obj, _ = DriverPresence.objects.update_or_create(
        session_key=session_key,
        defaults={
            "lat": float(lat), "lng": float(lng),
            "heading": float(heading) if heading is not None else None,
            "is_car": bool(is_car),
            "label": (label or "")[:80],
            "last_seen": timezone.now(),
        })
    return obj


def remove_driver_presence(session_key):
    from .models import DriverPresence
    if session_key:
        DriverPresence.objects.filter(session_key=session_key).delete()


def active_driver_presences(exclude_session=None):
    from .models import DriverPresence
    cutoff = timezone.now() - timedelta(seconds=DRIVER_PRESENCE_TTL)
    DriverPresence.objects.filter(last_seen__lt=cutoff).delete()
    qs = DriverPresence.objects.filter(last_seen__gte=cutoff, is_car=True)
    if exclude_session:
        qs = qs.exclude(session_key=exclude_session)
    return [{
        "session_key": p.session_key,
        "label": p.label or "Driver",
        "lat": p.lat,
        "lng": p.lng,
        "heading": p.heading,
        "last_seen": p.last_seen.isoformat(),
    } for p in qs]


def nearest_free_spot(lat, lng):
    """Find nearest free spot to a lat/lng."""
    state = parking_state()
    best = None
    best_d = None
    for row in state["rows"]:
        for spot in row["spots"]:
            if spot["is_taken"]:
                continue
            dist = _dist_m((lat, lng), (spot["lat"], spot["lng"]))
            if best_d is None or dist < best_d:
                best_d = dist
                best = {
                    "row_id": row["id"], "row_name": row["name"],
                    "spot_id": spot["id"], "spot_label": spot["label"],
                    "side": spot["side"], "number": spot["number"],
                    "lat": spot["lat"], "lng": spot["lng"],
                    "distance_m": round(dist, 1),
                    "free_in_row": row["free"],
                }
    return best
