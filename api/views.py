import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Sum, Count
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.decorators import (
    api_view, permission_classes, authentication_classes, throttle_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from .models import (
    User, Question, SolvedQuestion, HistoryEvent, Announcement,
    GameResult, PromoCode, PromoRedemption, SyncSection,
)
from .serializers import (
    UserSerializer, RegisterSerializer, MeUpdateSerializer,
    QuestionPublicSerializer, AnswerSerializer, ResultSerializer,
    AnnouncementSerializer,
)

# ================= SOZLAMALAR (xohlaganingizcha o'zgartiring) =================

BONUS_REWARDS = [(10, 10), (15, 15), (20, 20), (25, 25), (30, 30), (40, 40), (60, 60)]

QUESTION_COINS = 10
QUESTION_XP = 12

DAILY_COIN_CAP = 600

GAME_LIMITS = {
    "history_puzzle": {"coins": 110, "xp": 130},
    "memory":         {"coins": 80,  "xp": 100},
    "millionaire":    {"coins": 150, "xp": 180},
    "tugofwar":       {"coins": 60,  "xp": 80},
    "multiplayer":    {"coins": 60,  "xp": 80},
    "boardgames":     {"coins": 60,  "xp": 80},
    "pomodoro":       {"coins": 40,  "xp": 50},
}


# ================= YORDAMCHI FUNKSIYALAR =================

def todays_coins(user):
    today = timezone.localdate()
    total = GameResult.objects.filter(
        user=user, created_at__date=today
    ).aggregate(s=Sum("coins_earned"))["s"]
    return total or 0


def apply_reward(user, coins, xp):
    User.objects.filter(pk=user.pk).update(
        coins=F("coins") + coins, xp=F("xp") + xp
    )
    user.refresh_from_db(fields=["coins", "xp"])


def bonus_state(user):
    today = timezone.localdate()
    last = user.last_bonus_date
    if last == today:
        return today, False, user.bonus_streak
    if last == today - timedelta(days=1):
        return today, True, user.bonus_streak % 7 + 1
    return today, True, 1


# ================= ENDPOINTLAR =================

# HEAD ham ruxsat: UptimeRobot HEAD yuboradi (aks holda 405 chiqadi)
@api_view(["GET", "HEAD"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def health(request):
    return Response({"status": "ok", "message": "KHUMCHA gaming portal API ishlayapti"})


class RegisterView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        refresh = RefreshToken.for_user(user)
        return Response(
            {
                "user": UserSerializer(user).data,
                "access": str(refresh.access_token),
                "refresh": str(refresh),
            },
            status=201,
        )


class MeView(APIView):
    def get(self, request):
        return Response(UserSerializer(request.user).data)

    def patch(self, request):
        serializer = MeUpdateSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(UserSerializer(request.user).data)


class LeaderboardView(APIView):
    def get(self, request):
        by = request.query_params.get("by", "xp")
        field = "coins" if by == "coins" else "xp"

        students = User.objects.filter(role=User.Role.STUDENT)
        top = (
            students.annotate(badge_count=Count("badges"))
            .order_by(f"-{field}", "id")[:50]
        )
        rows = [
            {
                "rank": i + 1,
                "id": u.id,
                "name": u.get_full_name() or u.username,
                "school_class": u.school_class,
                "xp": u.xp,
                "coins": u.coins,
                "level": u.level,
                "badge_count": u.badge_count,
            }
            for i, u in enumerate(top)
        ]

        my_value = getattr(request.user, field)
        my_rank = students.filter(**{f"{field}__gt": my_value}).count() + 1

        return Response(
            {"by": field, "total_students": students.count(), "my_rank": my_rank, "results": rows}
        )


class SubjectListView(APIView):
    def get(self, request):
        data = (
            Question.objects.filter(is_active=True)
            .values("subject")
            .annotate(count=Count("id"))
            .order_by("subject")
        )
        return Response(list(data))


class QuestionListView(APIView):
    """GET /api/questions/?subject=Matematika&count=10
    Faqat foydalanuvchi hali to'g'ri yechmagan savollarni qaytaradi."""

    def get(self, request):
        base = Question.objects.filter(is_active=True)
        subject = request.query_params.get("subject")
        if subject:
            base = base.filter(subject=subject)

        total = base.count()
        remaining = base.exclude(solved_by__user=request.user)
        try:
            count = int(request.query_params.get("count", 10))
        except ValueError:
            count = 10
        count = max(1, min(count, 30))

        questions = list(remaining.order_by("?")[:count])
        return Response(
            {
                "total": total,
                "solved": total - remaining.count(),
                "all_done": total > 0 and len(questions) == 0,
                "questions": QuestionPublicSerializer(questions, many=True).data,
            }
        )


class AnswerView(APIView):
    """Javobni SERVER tekshiradi. Mukofot har savol uchun faqat bir marta beriladi."""

    def post(self, request):
        s = AnswerSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        question = get_object_or_404(Question, pk=s.validated_data["question_id"], is_active=True)
        correct = s.validated_data["selected_index"] == question.correct_index

        coins = xp = 0
        cap_reached = False

        if correct:
            room = max(0, DAILY_COIN_CAP - todays_coins(request.user))
            if room == 0:
                cap_reached = True  # savol yechilgan deb belgilanmaydi, ertaga qayta chiqadi
            else:
                with transaction.atomic():
                    _, created = SolvedQuestion.objects.get_or_create(
                        user=request.user, question=question
                    )
                    if created:
                        coins = min(QUESTION_COINS, room)
                        xp = QUESTION_XP
                        cap_reached = coins < QUESTION_COINS
                        GameResult.objects.create(
                            user=request.user, game="tests", score=1,
                            coins_earned=coins, xp_earned=xp,
                        )
                        apply_reward(request.user, coins, xp)

        return Response(
            {
                "correct": correct,
                "correct_index": question.correct_index,
                "explanation": question.explanation,
                "coins_earned": coins,
                "xp_earned": xp,
                "daily_cap_reached": cap_reached,
                "user": UserSerializer(request.user).data,
            }
        )


class ResultView(APIView):
    """Tarix Puzzle, Xotira, Millioner kabi o'yinlar natijasini qabul qiladi."""

    def post(self, request):
        s = ResultSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data

        limits = GAME_LIMITS.get(data["game"])
        if limits is None:
            return Response({"detail": "Noma'lum o'yin turi."}, status=400)

        coins = max(0, min(data["coins_earned"], limits["coins"]))
        xp = max(0, min(data["xp_earned"], limits["xp"]))

        room = max(0, DAILY_COIN_CAP - todays_coins(request.user))
        coins = min(coins, room)
        if room == 0:
            xp = 0

        with transaction.atomic():
            GameResult.objects.create(
                user=request.user, game=data["game"], score=data["score"],
                coins_earned=coins, xp_earned=xp,
            )
            apply_reward(request.user, coins, xp)

        return Response(
            {
                "coins_earned": coins,
                "xp_earned": xp,
                "daily_cap_reached": room == 0 or coins < data["coins_earned"],
                "user": UserSerializer(request.user).data,
            },
            status=201,
        )


class BonusStatusView(APIView):
    def get(self, request):
        _, can_claim, day = bonus_state(request.user)
        return Response(
            {
                "can_claim": can_claim,
                "day": day,
                "rewards": [
                    {"day": i + 1, "coins": c, "xp": x}
                    for i, (c, x) in enumerate(BONUS_REWARDS)
                ],
            }
        )


class BonusClaimView(APIView):
    def post(self, request):
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            today, can_claim, day = bonus_state(user)
            if not can_claim:
                return Response({"detail": "Bugungi bonus allaqachon olingan."}, status=400)

            coins, xp = BONUS_REWARDS[day - 1]
            user.coins += coins
            user.xp += xp
            user.bonus_streak = day
            user.last_bonus_date = today
            user.save(update_fields=["coins", "xp", "bonus_streak", "last_bonus_date"])

        return Response(
            {"day": day, "coins_earned": coins, "xp_earned": xp, "user": UserSerializer(user).data}
        )


class AnnouncementListView(APIView):
    def get(self, request):
        items = Announcement.objects.all()[:5]
        return Response(AnnouncementSerializer(items, many=True).data)


class PromoThrottle(UserRateThrottle):
    scope = "promo"  # kodlarni taxmin qilib topishdan himoya


class RedeemPromoView(APIView):
    throttle_classes = [PromoThrottle]

    def post(self, request):
        code = str(request.data.get("code", "")).strip().upper()
        if not code:
            return Response({"detail": "Promokodni kiriting."}, status=400)

        with transaction.atomic():
            promo = (
                PromoCode.objects.select_for_update()
                .filter(code=code, is_active=True)
                .first()
            )
            if not promo:
                return Response({"detail": "Bunday promokod mavjud emas."}, status=400)
            if promo.expires_at and promo.expires_at < timezone.now():
                return Response({"detail": "Promokod muddati tugagan."}, status=400)
            if PromoRedemption.objects.filter(promo=promo, user=request.user).exists():
                return Response({"detail": "Siz bu promokodni allaqachon ishlatgansiz."}, status=400)
            if promo.max_uses and promo.redemptions.count() >= promo.max_uses:
                return Response({"detail": "Promokod limiti tugagan."}, status=400)

            PromoRedemption.objects.create(promo=promo, user=request.user)
            apply_reward(request.user, promo.coins, promo.xp)

        return Response(
            {"coins_earned": promo.coins, "xp_earned": promo.xp, "user": UserSerializer(request.user).data}
        )


# ================= O'YIN KONTENTI (hamma uchun ochiq, login kerak emas) =================

class HistoryContentView(APIView):
    """Tarix Puzzle voqealari. Admin panelda qo'shilgan voqealar shu yerdan olinadi."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request):
        rows = HistoryEvent.objects.filter(is_active=True).values(
            "id", "year", "event", "hint", "cat"
        )
        return Response(list(rows))


# ================= SINXRONIZATSIYA (server.ts ning o'rniga) =================
# Frontend /api/data, /api/rooms ... ga so'rov yuboradi, ma'lumot bazada saqlanadi.

SYNC_META = "_meta"
SYNC_SECTIONS = [
    "settings", "questions", "schedule", "teachers", "library", "promos",
    "announcements", "homework", "quests", "users", "teacher_accounts",
    "board_rooms", "reviews",
    # kengaytmalar
    "classes", "notifications", "quest_progress",
    "classifieds",
    "vijdon",
    "teams",
    "credits", "spins",
    "weekly_battles",
]
# XAVFSIZLIK: synced `users` section parollarsiz (scrub) + JWT alohida (auth_user); teacher_accounts himoyalangan.
# Coin almashish/`users` sync uchun `users` protected ro'yxatdan chiqarildi; server-authoritative `/api/transfer` tavsiya.
PROTECTED_SECTIONS = {"teacher_accounts"}

# Hech qachon sync'da saqlanmaydigan/qaytarilmaydigan maxfiy maydonlar
SECRET_FIELDS = {"password", "password2", "newPassword", "oldPassword", "__proto__", "constructor", "prototype"}


def _scrub(value):
    """Maxfiy maydonlarni rekursiv olib tashlaydi + prototype pollution'dan himoya."""
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in SECRET_FIELDS and isinstance(k, str)}
    return value

ROOM_MAX_AGE_MS = 6 * 60 * 60 * 1000
BACKUP_SLOTS = 10


def _now_ms():
    return int(time.time() * 1000)


def _can_write_protected(user):
    """Faqat admin (staff/superuser) yoki o'qituvchi himoyalangan bo'limlarni yoza oladi."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_staff or user.is_superuser:
        return True
    return getattr(user, "role", None) == getattr(User.Role, "TEACHER", "teacher")


def _body(request):
    data = request.data
    return data if isinstance(data, dict) else {}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _item_key(item):
    if isinstance(item, dict):
        return item.get("id") or item.get("username")
    return None


def _merge_items(old, new, removed=frozenset()):
    merged = {}
    for item in list(old if isinstance(old, list) else []) + list(new if isinstance(new, list) else []):
        k = _item_key(item)
        if k is not None:
            merged[k] = item
    result = []
    for item in merged.values():
        if item.get("id") in removed or item.get("username") in removed:
            continue
        result.append(item)
    return result


def _room_key(room):
    if isinstance(room, dict):
        for f in ("id", "code", "roomId", "roomCode"):
            if room.get(f):
                return str(room[f])
    return None


def _room_time(room):
    for f in ("updatedAt", "lastUpdated", "lastActivity", "updated", "createdAt"):
        n = _num(room.get(f))
        if n is not None:
            return n
    return None


def _merge_rooms(old, new):
    merged = {}
    for room in list(old if isinstance(old, list) else []) + list(new if isinstance(new, list) else []):
        k = _room_key(room)
        if k is None:
            continue
        prev = merged.get(k)
        if prev is not None:
            t_old, t_new = _room_time(prev), _room_time(room)
            if t_old is not None and t_new is not None and t_new < t_old:
                continue
        merged[k] = room

    now = _now_ms()
    result = []
    for room in merged.values():
        t = _room_time(room)
        if t is not None and t > 1e11 and now - t > ROOM_MAX_AGE_MS:
            continue
        result.append(room)
    return result


def _read_db():
    db = {}
    for row in SyncSection.objects.all():
        if row.key == SYNC_META:
            db["version"] = row.data.get("version", 1)
            db["lastUpdated"] = row.data.get("lastUpdated", _now_ms())
        elif row.key.startswith("_"):
            continue
        else:
            db[row.key] = _scrub(row.data)
    db.setdefault("version", 1)
    db.setdefault("lastUpdated", _now_ms())
    return db


def _bump():
    """Faqat transaction.atomic() ichida chaqiring."""
    for attempt in range(3):
        try:
            with transaction.atomic():
                meta, _ = SyncSection.objects.select_for_update().get_or_create(
                    key=SYNC_META,
                    defaults={"data": {"version": 1, "lastUpdated": _now_ms()}},
                )
                meta.data = {
                    "version": meta.data.get("version", 1) + 1,
                    "lastUpdated": _now_ms(),
                }
                meta.save()
                return meta.data
        except IntegrityError:
            if attempt == 2:
                raise


def _set_section(key, data):
    for attempt in range(3):
        try:
            with transaction.atomic():
                SyncSection.objects.update_or_create(key=key, defaults={"data": data})
                return
        except IntegrityError:
            if attempt == 2:
                raise


@api_view(["GET", "HEAD"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def sync_version(request):
    meta = SyncSection.objects.filter(key=SYNC_META).first()
    if meta:
        version = meta.data.get("version", 1)
        last = meta.data.get("lastUpdated", _now_ms())
    else:
        version, last = 1, _now_ms()
    return Response({"version": version, "lastUpdated": last})


@api_view(["GET", "HEAD"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def sync_data(request):
    return Response(_read_db())


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])  # Cross-device sync; `scrub` + allowlist; protected `teacher_accounts` himoyalangan
def sync_update(request):
    body = _body(request)
    section = body.get("section")
    if not isinstance(section, str) or section not in SYNC_SECTIONS:
        return Response({"error": "Invalid section"}, status=400)
    if section in SECRET_FIELDS:
        return Response({"error": "Invalid section"}, status=400)
    data = body.get("data")
    if data is None:
        return Response({"error": "data kerak"}, status=400)
    removed = {str(x) for x in (body.get("removed") or [])}

    if section in PROTECTED_SECTIONS and not isinstance(data, list):
        return Response({"error": "List kerak"}, status=400)

    # XAVFSIZLIK: himoyalangan bo'limlarni faqat admin/o'qituvchi o'zgartira oladi
    if section in PROTECTED_SECTIONS and not _can_write_protected(request.user):
        return Response({"error": "Bu bo'limni o'zgartirish huquqingiz yo'q"}, status=403)

    data = _scrub(data)

    with transaction.atomic():
        meta = _bump()

        if section in PROTECTED_SECTIONS:
            existing = SyncSection.objects.filter(key=section).first()
            old = existing.data if existing else []
            if old:
                _set_section(f"_backup_{section}_{meta['version'] % BACKUP_SLOTS}", old)
            data = _merge_items(old, data, removed)

        _set_section(section, data)

    result = {"success": True, "section": section, **meta}
    if section in PROTECTED_SECTIONS:
        result["data"] = data
    return Response(result)


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])  # Cross-device sync; maxfiy `teacher_accounts`/protected himoyalangan
def sync_initial(request):
    payload = _body(request)
    with transaction.atomic():
        changed = False
        existing = {r.key: r.data for r in SyncSection.objects.all()}
        for s in SYNC_SECTIONS:
            incoming = _scrub(payload.get(s))
            if not incoming:
                continue
            if s in PROTECTED_SECTIONS:
                if not isinstance(incoming, list) or not _can_write_protected(request.user):
                    continue
                merged = _merge_items(existing.get(s) or [], incoming)
                if merged != (existing.get(s) or []):
                    _set_section(s, merged)
                    changed = True
            elif not existing.get(s):
                _set_section(s, incoming)
                changed = True
        if changed:
            _bump()
    db = _read_db()
    return Response({"success": True, "version": db["version"], "data": db})


@api_view(["GET", "HEAD"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def rooms_get(request):
    row = SyncSection.objects.filter(key="rooms").first()
    rooms = _merge_rooms(row.data if row else [], [])
    return Response({"rooms": rooms})


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])  # Cross-device; scrub + allowlist
def rooms_sync(request):
    body = _body(request)
    rooms = body.get("rooms")
    if not isinstance(rooms, list):
        return Response({"error": "Rooms must be array"}, status=400)
    removed = {str(x) for x in (body.get("removed") or [])}

    with transaction.atomic():
        meta = _bump()
        row = SyncSection.objects.filter(key="rooms").first()
        merged = _merge_rooms(row.data if row else [], rooms)
        if removed:
            merged = [r for r in merged if _room_key(r) not in removed]
        _set_section("rooms", merged)
    return Response({"success": True, "count": len(merged), "rooms": merged, **meta})