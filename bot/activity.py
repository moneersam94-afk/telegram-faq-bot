"""عدّاد التفاعل في قروب واحد: نقاط وإحصائيات لكل عضو، والمدير يطلب الأفضل لأي مدة بالأمر /top.

تُحفظ أرقام كل عضو لكل يوم (بتوقيت غرينتش) بدون نص الرسائل:
    activity[اليوم][العضو] = [كل الرسائل، المحسوبة منها، الصور، مواعيد شارك فيها بصورة (بتّات)]
قيم النقاط في content.json ← activity، وتُحسب عند الطلب، ومجموعها جمع مباشر للأيام، فنقاط أي مدة
تساوي دائمًا مجموع نقاط أجزائها.
"""

from __future__ import annotations

import html
import re
import zlib
from datetime import date, datetime, timedelta, timezone

from bot.alarm import MONTHS, ar_count
from bot.telegram import TelegramError
from bot.ui import BLUE, GREEN, RED, Reply, btn, kb

UTC = timezone.utc
CONTENT_KEYS = ("text", "caption", "photo", "video", "animation", "sticker", "voice", "audio",
                "document", "video_note")
POINT_FORMS = ("نقطة واحدة", "نقطتان", "نقاط", "نقطة")
COUNTS = (10, 20, 50)
PRINT_SIZE = 6
PAGE = 20          # أعضاء في الرسالة الواحدة (حد تلجرام 4096 حرفًا)
PUBLISH_MAX = 50   # كل اسم منشور يصله إشعار، فلا ننشر المئات
EXCLUDE_HELP = ("🚫 اكتب يوزر العضو مثل @ahmad، أو رقم ترتيبه في القائمة مثل: 3\n"
                "للإلغاء: /cancel")
LIMIT_HELP = "✏️ اكتب العدد الذي تريد رؤيته، مثل: 35\nللإلغاء: /cancel"
MEDALS = ("🥇", "🥈", "🥉")
CUSTOM_HELP = ("🗓 اكتب المدة: من تاريخ إلى تاريخ، مثل:\n1/1 7/1\nأو مع السنة:\n"
               "2027-01-01 2027-01-07\n\nويمكنك كتابة يوم واحد فقط. للإلغاء: /cancel")


def fingerprint(words: list[str]) -> list[str]:
    """بصمة قصيرة للنص (لا يمكن قراءته منها): أصغر 6 قيم من كل كلمتين متتاليتين."""
    clean = ["".join(c for c in w if c.isalpha() and c != "ـ") for w in words]
    pairs = {zlib.crc32(f"{a} {b}".encode()) & 0xFFFFF for a, b in zip(clean, clean[1:])}
    return [f"{h:05x}" for h in sorted(pairs)[:PRINT_SIZE]]


def similar(mine: list[str], other: str) -> bool:
    """نفس النص تقريبًا: أكثر من نصف قيم البصمة مشتركة."""
    return sum(h in other for h in mine) * 2 > max(len(mine), len(other) // 5)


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
        self._recent: dict = {}  # {(اليوم، العضو): وقت آخر رسالة محسوبة}

    # ------------------------------------------------------------- counting

    def record(self, msg: dict, long: bool = False):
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
            if not forwarded and not long and row[1] < self.cfg["message_cap"] and \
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
        if (len(words) < self.cfg["min_words"] or text.startswith("/")
                or ts - self._recent.get((day, uid), 0) < self.cfg["cooldown_seconds"]
                or self._repeated(day, uid, words)):
            return False
        self._recent[(day, uid)] = ts
        return True

    def _repeated(self, day: str, uid: str, words: list[str]) -> bool:
        """تشبه رسالة سابقة له، أو رسالة طويلة نسبيًا (8 كلمات) لأي عضو، خلال آخر أيام."""
        prints = self.app.store.data["prints"]  # {اليوم: {العضو: [بصمات رسائله المحسوبة]}}
        oldest = (date.fromisoformat(day) - timedelta(days=self.cfg["repeat_days"] - 1)).isoformat()
        for old in [d for d in prints if d < oldest]:
            del prints[old]
        mine, full = fingerprint(words), PRINT_SIZE * 5
        shared = len(words) >= 8
        for people in prints.values():
            for who, texts in people.items():
                if (who == uid or shared) and any(
                        similar(mine, t) for t in texts if who == uid or len(t) == full):
                    return True
        prints.setdefault(day, {}).setdefault(uid, []).append("".join(mine))
        return False

    # -------------------------------------------------------------- ranking

    def _admin_ids(self) -> set[str]:
        members = self.app.api.call("getChatAdministrators", chat_id="@" + self.group)
        return {str(m["user"]["id"]) for m in members}

    def rank(self, start: date, end: date, exclude=(),
             zero: bool = False) -> tuple[list[dict], int, int]:
        """(الأعضاء مرتبين بالنقاط، مجموع رسائل القروب، عدد من كتبوا) بين يومين شاملين."""
        store = self.app.store
        with store.lock:
            rows = [(u, *r) for d, day in store.data["activity"].items()
                    if start.isoformat() <= d <= end.isoformat() for u, r in day.items()]
            members = {u: dict(m) for u, m in store.data["members"].items()}
            exclude = {*exclude, *store.data["excluded"]}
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
        ranked = sorted((s for s in stats.values() if (s["points"] or zero) and s["id"] not in exclude),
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
        first, out = self._first_day(), self.app.store.data["excluded"]
        _, msgs, people = self.rank(_today(), _today())
        since = (f"📅 العد بدأ: {day_label(first)}\n"
                 f"💬 اليوم حتى الآن: الرسائل {msgs} · المشاركون {people}" if first
                 else "⏳ لم تُسجَّل أي رسالة بعد. سيبدأ العد مع أول رسالة في القروب.")
        return Reply(f"🏆 تفاعل القروب @{self.group}\n\n{since}\n\nاختر المدة 👇", kb([
            [btn("📅 اليوم", "tp:d:1"), btn("📅 أمس", "tp:y")],
            [btn("📆 آخر 7 أيام", "tp:d:7"), btn("📆 آخر 30 يومًا", "tp:d:30")],
            [btn("🗓 من تاريخ إلى تاريخ", "tp:c", BLUE)],
            [btn("🏅 كل الأيام", "tp:all")],
            [btn(f"🚫 المستبعدون ({len(out)})", "tp:out")] if out else []]))

    def _pages(self, start: date, end: date, limit: int, public: bool = False) -> list[str]:
        """الترتيب مقسّمًا إلى رسائل. limit=0 يعني كل المشاركين، حتى من ليس له نقاط."""
        note, admins = "", set()
        try:
            admins = self._admin_ids()
        except (TelegramError, OSError) as e:
            print("activity: admins not loaded:", e, flush=True)
            note = "\n\n⚠️ لم أستطع معرفة المشرفين، فقد يظهرون في الترتيب."
        ranked, msgs, people = self.rank(start, end, admins, zero=not limit)
        title = f"🏆 أفضل {limit}" if limit else f"👥 كل المشاركين ({len(ranked)})"
        ranked = ranked[:limit or None]
        count = max(1, -(-len(ranked) // PAGE))
        out = []
        for page in range(count):
            head = f"{title} | {range_label(start, end)}"
            lines = [head + (f"\n📄 صفحة {page + 1} من {count}" if count > 1 else "")]
            for i, s in enumerate(ranked[page * PAGE:(page + 1) * PAGE], page * PAGE):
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
            if page == count - 1 or not public:
                lines.append(f"📊 القروب كله: الرسائل {msgs} · المشاركون {people}")
            out.append("\n\n".join(lines) + ("" if public else note))
        return out

    def show(self, start: date, end: date, limit: int = 10, page: int = 0) -> Reply:
        pages, first = self._pages(start, end, limit), self._first_day()
        page = max(0, min(page, len(pages) - 1))
        text = pages[page]
        if first and start < first:
            text += f"\n\nℹ️ العد بدأ يوم {day_label(first)}، فما قبله غير محسوب."
        span = f"{start:%Y%m%d}:{end:%Y%m%d}"

        def view(label: str, n: int, p: int = 0) -> dict:
            return btn(("✅ " if n == limit and label[0] not in "◀▶📄" else "") + label,
                       f"tp:v:{span}:{n}:{p}")

        other = limit not in (0, *COUNTS)
        publish = limit if 0 < limit <= PUBLISH_MAX else PUBLISH_MAX
        nav = [view("◀️ السابق", limit, page - 1)] if page else []
        if len(pages) > 1:
            nav.append(view(f"📄 {page + 1} / {len(pages)}", limit, page))
        if page < len(pages) - 1:
            nav.append(view("▶️ التالي", limit, page + 1))
        return Reply(text, kb([
            nav,
            [view(f"أول {n}", n) for n in COUNTS],
            [btn(f"✅ أول {limit}" if other else "✏️ عدد آخر", f"tp:n:{span}"),
             view("👥 الكل", 0)],
            [btn(f"📣 نشر أول {publish}", f"tp:pub:{span}:{publish}")],
            [btn("🚫 استبعاد عضو", f"tp:x:{span}")],
            [btn("⬅️ مدة أخرى", "tp")]]))

    # ------------------------------------------------------------- exclusion

    def _name(self, uid: str) -> str:
        m = self.app.store.data["members"].get(uid) or {}
        return (m.get("n") or "عضو")[:30] + (f" (@{m['u']})" if m.get("u") else "")

    def on_exclude(self, ctx, text: str, span: str):
        """المدير كتب يوزر العضو أو رقم ترتيبه في القائمة التي أمامه."""
        who, uid = text.strip(), None
        if who.isdecimal():
            try:
                ranked = self.rank(*self._span(span.split(":")), self._admin_ids(), zero=True)[0]
            except (TelegramError, OSError):
                ranked = []
            if 0 < int(who) <= len(ranked):
                uid = ranked[int(who) - 1]["id"]
        elif who:
            name = who.lstrip("@").lower()
            uid = next((u for u, m in self.app.store.data["members"].items()
                        if (m.get("u") or "").lower() == name), None)
        if not uid:
            ctx.app.pending[ctx.chat_id] = {"act": "exclude", "span": span}
            ctx.send("❌ لم أجد هذا العضو.\n\n" + EXCLUDE_HELP)
            return
        ctx.send(f"🚫 أستبعد {self._name(uid)} من الترتيب؟\n"
                 "لن يظهر في أي مدة حتى ترجعه. نقاطه تبقى محفوظة، ولا يصله أي إشعار.",
                 kb([[btn("نعم، استبعده", f"tp:ban:{uid}", RED), btn("✖️ إلغاء", "tp")]]))

    def _excluded(self, toast: str | None = None) -> Reply:
        out = list(self.app.store.data["excluded"])
        if not out:
            return self.menu()
        return Reply("🚫 المستبعدون من الترتيب\n\nاضغط على الاسم لإرجاعه بكل نقاطه 👇",
                     kb([[btn(f"↩️ {self._name(u)}", f"tp:unban:{u}")] for u in out[:90]]
                        + [[btn("⬅️ رجوع", "tp")]]), toast)

    def on_limit(self, ctx, text: str, span: str):
        """المدير كتب العدد الذي يريد رؤيته."""
        limit = min(int(text), 9999) if text.isdecimal() else 0
        if limit < 1:
            ctx.app.pending[ctx.chat_id] = {"act": "limit", "span": span}
            ctx.send("❌ " + LIMIT_HELP)
            return
        reply = self.show(*self._span(span.split(":")), limit)
        ctx.send(reply.text, reply.markup)

    @staticmethod
    def _span(parts: list[str]) -> tuple[date, date]:
        start, end = (datetime.strptime(p, "%Y%m%d").date() for p in parts)
        return start, end

    def on_range(self, ctx, text: str):
        """المدير كتب مدة مخصصة."""
        try:
            start, end = parse_range(text, _today())
        except ValueError:
            ctx.app.pending[ctx.chat_id] = {"act": "range"}
            ctx.send("❌ لم أفهم التاريخ.\n\n" + CUSTOM_HELP)
            return
        reply = self.show(start, end)
        ctx.send(reply.text, reply.markup)

    def on_callback(self, ctx, parts: list[str]) -> Reply:
        if not ctx.is_admin:
            raise ValueError("not an admin")
        act, today = parts[1] if len(parts) > 1 else "", _today()
        if act == "":
            return self.menu()
        if act == "all":
            return self.show(self._first_day() or today, today)
        if act == "d":
            return self.show(today - timedelta(days=int(parts[2]) - 1), today)
        if act == "y":
            return self.show(today - timedelta(days=1), today - timedelta(days=1))
        if act == "c":
            ctx.app.pending[ctx.chat_id] = {"act": "range"}
            return Reply(CUSTOM_HELP)
        if act == "out":
            return self._excluded()
        if act in ("ban", "unban"):
            uid, store = str(int(parts[2])), self.app.store
            with store.lock:
                if act == "ban":
                    store.data["excluded"][uid] = 1
                else:
                    store.data["excluded"].pop(uid, None)
                store.mark_dirty()
            return self._excluded("🚫 تم الاستبعاد" if act == "ban" else "↩️ رجع للترتيب")
        start, end = self._span(parts[2:4])
        if act == "x":
            ctx.app.pending[ctx.chat_id] = {"act": "exclude", "span": ":".join(parts[2:4])}
            ctx.send(EXCLUDE_HELP)
            return Reply(toast="🚫 اكتب اليوزر أو الرقم")
        if act == "n":
            ctx.app.pending[ctx.chat_id] = {"act": "limit", "span": ":".join(parts[2:4])}
            ctx.send(LIMIT_HELP)
            return Reply(toast="✏️ اكتب العدد")
        limit = int(parts[4])
        if act == "v":
            return self.show(start, end, limit, int(parts[5]))
        if act == "pub":
            return Reply(f"📣 أنشر أفضل {limit} ({range_label(start, end)}) في @{self.group}؟\n"
                         "سيصل إشعار لكل عضو في القائمة.",
                         kb([[btn("✅ نشر", ":".join(["tp", "go", *parts[2:5]]), GREEN),
                              btn("✖️ إلغاء", f"tp:v:{':'.join(parts[2:5])}:0")]]))
        if act == "go":
            try:
                for text in self._pages(start, end, limit, public=True):
                    self.app.api.call("sendMessage", chat_id="@" + self.group, parse_mode="HTML",
                                      text=text)
            except TelegramError as e:
                return Reply(f"❌ لم أستطع النشر: {e.description}", kb([[btn("⬅️ رجوع", "tp")]]))
            return Reply("✅ نُشرت النتائج في القروب.", kb([[btn("⬅️ مدة أخرى", "tp")]]))
        raise ValueError(act)
