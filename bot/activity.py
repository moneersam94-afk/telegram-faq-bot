"""عدّاد التفاعل في قروب واحد: نقاط وإحصائيات لكل عضو، والمدير يطلب الأفضل لأي مدة بالأمر /top.

تُحفظ أرقام كل عضو لكل يوم (بتوقيت غرينتش) بدون نص الرسائل:
    activity[اليوم][العضو] = [كل الرسائل، المحسوبة منها، الصور، مواعيد شارك فيها بصورة (بتّات)]
قيم النقاط في content.json ← activity، وتُحسب عند الطلب، ومجموعها جمع مباشر للأيام، فنقاط أي مدة
تساوي دائمًا مجموع نقاط أجزائها.
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone

from bot.alarm import MONTHS, ar_count
from bot.telegram import TelegramError
from bot.ui import GREEN, Reply, btn, kb

UTC = timezone.utc
CONTENT_KEYS = ("text", "caption", "photo", "video", "animation", "sticker", "voice", "audio",
                "document", "video_note")
POINT_FORMS = ("نقطة واحدة", "نقطتان", "نقاط", "نقطة")
MEDALS = ("🥇", "🥈", "🥉")
CUSTOM_HELP = ("🗓 اكتب المدة: من تاريخ إلى تاريخ، مثل:\n1/1 7/1\nأو مع السنة:\n"
               "2027-01-01 2027-01-07\n\nويمكنك كتابة يوم واحد فقط. للإلغاء: /cancel")


def _today() -> date:
    return datetime.now(UTC).date()


def day_label(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if d.year != _today().year else "")


def points_label(p: float) -> str:
    return ar_count(int(p), POINT_FORMS) if p == int(p) else f"{p:g} نقطة"


def range_label(a: date, b: date) -> str:
    return day_label(a) if a == b else f"من {day_label(a)} إلى {day_label(b)}"


def parse_range(text: str, today: date) -> tuple[date, date]:
    """يفهم 2027-01-05 و5/1 و5/1/2027 (يوم/شهر). بدون سنة: أقرب تاريخ مضى."""
    days = []
    for tok in re.findall(r"\d+(?:[-/]\d+)+", text):
        n = [int(x) for x in re.split(r"[-/]", tok)]
        if len(n) == 3:
            days.append(date(*n) if n[0] > 31 else date(n[2], n[1], n[0]))
        elif len(n) == 2:
            d = date(today.year, n[1], n[0])
            days.append(d if d <= today else date(today.year - 1, n[1], n[0]))
        else:
            raise ValueError(tok)
    if len(days) not in (1, 2):
        raise ValueError(text)
    return min(days), max(days)


class Activity:
    def __init__(self, app):
        self.app = app
        self.cfg = app.content["activity"]
        self.group = self.cfg["group"].lstrip("@")
        # في الذاكرة فقط، لمنع التكرار والإغراق: {(اليوم، العضو): (وقت آخر رسالة محسوبة، نصوص اليوم)}
        self._recent: dict = {}

    # ------------------------------------------------------------- counting

    def record(self, msg: dict):
        user, store = msg.get("from") or {}, self.app.store
        if ((msg["chat"].get("username") or "").lower() != self.group.lower() or not store.ready
                or not user.get("id") or user.get("is_bot") or msg.get("sender_chat")
                or not any(k in msg for k in CONTENT_KEYS)):
            return
        now = datetime.fromtimestamp(msg["date"], UTC)
        day, uid = now.date().isoformat(), str(user["id"])
        photo = "photo" in msg or (msg.get("document") or {}).get("mime_type", "").startswith("image/")
        forwarded = "forward_origin" in msg
        with store.lock:
            days = store.data["activity"]
            if day not in days:
                oldest = (now.date() - timedelta(days=self.cfg["keep_days"] - 1)).isoformat()
                for old in [d for d in days if d < oldest]:
                    del days[old]
                self._recent = {k: v for k, v in self._recent.items() if k[0] >= day}
            row = days.setdefault(day, {}).setdefault(uid, [0, 0, 0, 0])
            row[0] += 1
            if not forwarded and row[1] < self.cfg["message_cap"] and \
                    self._counts(day, uid, msg.get("text") or msg.get("caption") or "", msg["date"]):
                row[1] += 1
            if photo:
                row[2] += 1
                if not forwarded:
                    for i, ev in enumerate(self.app.alarm.events):
                        if self.app.alarm.open_window(ev, now):
                            row[3] |= 1 << i
            name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
            store.data["members"][uid] = {"n": name, "u": user.get("username") or ""}
            store.mark_lazy()

    def _counts(self, day: str, uid: str, text: str, ts: int) -> bool:
        """رسالة حقيقية: كلمات كافية، ليست أمرًا ولا مكررة، ومضت المهلة بعد آخر رسالة محسوبة."""
        words = [w for w in text.lower().split() if sum(c.isalpha() for c in w) >= 2]
        last, seen = self._recent.get((day, uid), (0, set()))
        key = " ".join(words)
        if (len(words) < self.cfg["min_words"] or text.startswith("/") or key in seen
                or ts - last < self.cfg["cooldown_seconds"]):
            return False
        self._recent[(day, uid)] = (ts, seen | {key})
        return True

    # -------------------------------------------------------------- ranking

    def _admin_ids(self) -> set[str]:
        members = self.app.api.call("getChatAdministrators", chat_id="@" + self.group)
        return {str(m["user"]["id"]) for m in members}

    def rank(self, start: date, end: date, exclude=()) -> tuple[list[dict], int, int]:
        """(الأعضاء مرتبين بالنقاط، مجموع رسائل القروب، عدد من كتبوا) بين يومين شاملين."""
        store = self.app.store
        with store.lock:
            rows = [(u, *r) for d, day in store.data["activity"].items()
                    if start.isoformat() <= d <= end.isoformat() for u, r in day.items()]
            members = {u: dict(m) for u, m in store.data["members"].items()}
        stats: dict[str, dict] = {}
        for uid, msgs, counted, photos, mask in rows:
            s = stats.setdefault(uid, {"id": uid, "msgs": 0, "photos": 0, "points": 0,
                                       **members.get(uid, {"n": "", "u": ""})})
            s["msgs"] += msgs
            s["photos"] += photos
            s["points"] += counted + self.cfg["photo_points"] * bin(mask).count("1")
        msgs_total, writers = sum(s["msgs"] for s in stats.values()), len(stats)
        for uid, per_day in self.app.invites.stable(start, end).items():
            s = stats.setdefault(uid, {"id": uid, "msgs": 0, "photos": 0, "points": 0,
                                       **members.get(uid, {"n": "", "u": ""})})
            s["invited"] = sum(per_day.values())
            s["points"] += self.app.invites.points(per_day)
        ranked = sorted((s for s in stats.values() if s["points"] and s["id"] not in exclude),
                        key=lambda s: (-s["points"], -s["msgs"], s["id"]))
        return ranked, msgs_total, writers

    # ------------------------------------------------------------- admin UI

    def _first_day(self) -> date | None:
        """أقدم يوم فيه بيانات: الرسائل تُحذف بعد keep_days، والدعوات دائمة."""
        store = self.app.store
        with store.lock:
            days = [*store.data["activity"], *(d for _, d, _ in store.data["invites"].values())]
        return date.fromisoformat(min(days)) if days else None

    def menu(self) -> Reply:
        first = self._first_day()
        _, msgs, people = self.rank(_today(), _today())
        since = (f"📅 العد بدأ: {day_label(first)}\n"
                 f"💬 اليوم حتى الآن: الرسائل {msgs} · المشاركون {people}" if first
                 else "⏳ لم تُسجَّل أي رسالة بعد. سيبدأ العد مع أول رسالة في القروب.")
        return Reply(f"🏆 تفاعل القروب @{self.group}\n\n{since}\n\nاختر المدة 👇", kb([
            [btn("🏅 أقوى 20 (كل الأيام)", "tp:all")],
            [btn("اليوم", "tp:d:1"), btn("أمس", "tp:y")],
            [btn("آخر 7 أيام", "tp:d:7"), btn("آخر 30 يومًا", "tp:d:30")],
            [btn("🗓 من تاريخ إلى تاريخ", "tp:c")]]))

    def _result(self, start: date, end: date, limit: int, public: bool = False) -> str:
        note, admins = "", set()
        try:
            admins = self._admin_ids()
        except (TelegramError, OSError) as e:
            print("activity: admins not loaded:", e, flush=True)
            note = "\n\n⚠️ لم أستطع معرفة المشرفين، فقد يظهرون في الترتيب."
        ranked, msgs, people = self.rank(start, end, admins)
        lines = [f"🏆 أفضل {limit} | {range_label(start, end)}"]
        for i, s in enumerate(ranked[:limit]):
            name = (s["n"] or "عضو")[:30]
            if public:
                name = f'<a href="tg://user?id={s["id"]}">{html.escape(name)}</a>'
            elif s["u"]:
                name += f" (@{s['u']})"
            place = MEDALS[i] if i < 3 else f"{i + 1}."
            lines.append(f"{place} {name}: {points_label(s['points'])}\n"
                         f"💬 الرسائل {s['msgs']} · 📸 الصور {s['photos']}"
                         f" · 👥 الدعوات المستقرة {s.get('invited', 0)}")
        if not ranked:
            lines.append("لا توجد نقاط في هذه المدة.")
        lines.append(f"📊 القروب كله: الرسائل {msgs} · المشاركون {people}")
        return "\n\n".join(lines) + ("" if public else note)

    def show(self, start: date, end: date, limit: int) -> Reply:
        text, first = self._result(start, end, limit), self._first_day()
        if first and start < first:
            text += f"\n\nℹ️ العد بدأ يوم {day_label(first)}، فما قبله غير محسوب."
        return Reply(text, kb([
            [btn("📣 نشر في القروب", f"tp:pub:{start:%Y%m%d}:{end:%Y%m%d}:{limit}")],
            [btn("⬅️ مدة أخرى", "tp")]]))

    def on_range(self, ctx, text: str):
        """المدير كتب مدة مخصصة."""
        try:
            start, end = parse_range(text, _today())
        except ValueError:
            ctx.app.pending[ctx.chat_id] = {"act": "range"}
            ctx.send("❌ لم أفهم التاريخ.\n\n" + CUSTOM_HELP)
            return
        reply = self.show(start, end, 10)
        ctx.send(reply.text, reply.markup)

    def on_callback(self, ctx, parts: list[str]) -> Reply:
        if not ctx.is_admin:
            raise ValueError("not an admin")
        act, today = parts[1] if len(parts) > 1 else "", _today()
        if act == "":
            return self.menu()
        if act == "all":
            return self.show(self._first_day() or today, today, 20)
        if act == "d":
            return self.show(today - timedelta(days=int(parts[2]) - 1), today, 10)
        if act == "y":
            return self.show(today - timedelta(days=1), today - timedelta(days=1), 10)
        if act == "c":
            ctx.app.pending[ctx.chat_id] = {"act": "range"}
            return Reply(CUSTOM_HELP)
        start, end = (datetime.strptime(p, "%Y%m%d").date() for p in parts[2:4])
        limit = int(parts[4])
        if act == "pub":
            return Reply(f"📣 أنشر أفضل {limit} ({range_label(start, end)}) في @{self.group}؟\n"
                         "سيصل إشعار لكل عضو في القائمة.",
                         kb([[btn("✅ نشر", ":".join(["tp", "go", *parts[2:5]]), GREEN),
                              btn("✖️ إلغاء", "tp")]]))
        if act == "go":
            try:
                self.app.api.call("sendMessage", chat_id="@" + self.group, parse_mode="HTML",
                                  text=self._result(start, end, limit, public=True))
            except TelegramError as e:
                return Reply(f"❌ لم أستطع النشر: {e.description}", kb([[btn("⬅️ رجوع", "tp")]]))
            return Reply("✅ نُشرت النتائج في القروب.", kb([[btn("⬅️ مدة أخرى", "tp")]]))
        raise ValueError(act)
