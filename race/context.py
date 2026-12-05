from django.conf import settings


def role(request):
    ctx = {"vapid_public_key": getattr(settings, "VAPID_PUBLIC_KEY", "")}
    ctx["my_student"] = None
    ctx["my_candidate"] = None
    if request.user.is_authenticated:
        try:
            from .services import ensure_student_profile, candidate_for
            ctx["my_student"] = ensure_student_profile(request.user)
            ctx["my_candidate"] = candidate_for(request.user)
        except Exception:
            pass
    return ctx
