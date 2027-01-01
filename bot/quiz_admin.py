"""إدارة الاختبارات من /quiz: الإعدادات، الموعد، النشر، النتائج، الاستبعاد، القوالب، والمكتبة.

أزرارها تبدأ بـ qz، ولا يصل إليها إلا المدير.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone

from bot.activity import MEDALS, day_label, parse_range, points_label, range_label
from bot.alarm import clock
from bot.quizbank import CATS, LEVELS
from bot.ui import BLUE, GREEN, RED, Reply, btn, chunk, kb

UTC = timezone.utc
PAGE = 20
TIME_HELP = ("📅 اكتب الموعد بتوقيت غرينتش، مثل:\n22:00\nأو مع اليوم (يوم/شهر):\n5/1 22:00\n\n"
             "للإلغاء: /cancel")
# المفتاح: (العنوان، [(القيمة، الاسم)]، (أقل، أكثر) لرقم يكتبه المدير أو None)
OPTIONS = {
    "n": ("🔢 عدد الأسئلة", [(10, "10"), (20, "20"), (30, "30")], (3, 100)),
    "sec": ("⏱ وقت كل سؤال", [(15, "15 ثانية"), (20, "20 ثانية"), (30, "30 ثانية"),
                              (60, "60 ثانية")], (10, 300)),
    "mode": ("🎛 طريقة الاختبار", [("sync", "👥 نفس السؤال للجميع معًا (الأقوى)"),
                                 ("wait", "🔀 ترتيب مختلف، بلا تخطٍّ"),
                                 ("fast", "⚡ ترتيب مختلف، ينتقل بعد الإجابة")], None),
    "dur": ("⌛ مدة الاختبار بالدقائق", [(0, "🔗 مرتبطة بوقت الأسئلة"), (5, "5 دقائق"), (10, "10 دقائق"),
                                      (30, "30 دقيقة"), (60, "ساعة"), (1440, "يوم كامل")], (1, 10080)),
    "join": ("🚪 باب الدخول يُغلق بعد البدء بـ", [(1, "دقيقة"), (2, "دقيقتين"), (5, "5 دقائق"),
                                           (0, "مفتوح حتى النهاية")], (1, 1440)),
    "lvl": ("📊 الصعوبة", [("mix", "متنوعة (أغلبها متوسط وصعب)"), ("1", "سهل"), ("2", "متوسط"),
                          ("3", "صعب")], None),
    "who": ("👥 المشاركون", [("group", "أعضاء القروبات فقط"), ("all", "أي شخص")], None),
    "diff": ("🔀 أسئلة مختلفة لكل عضو", [(0, "لا"), (1, "نعم (يستهلك ضعف الأسئلة)")], None),
    # الحد 720 ساعة = quiz.DETAILS_DAYS: بعدها تُحذف تفاصيل المشاركين
    "frz": ("🧊 تجميد المشاركين بالساعات", [(0, "بدون تجميد"), (24, "يوم"), (72, "3 أيام"), (168, "أسبوع"),
                                         (720, "30 يومًا")], (1, 720)),
    "v_score": ("🎯 العضو يرى نقاطه", [("end", "بعد آخر سؤال"), ("close", "بعد الإغلاق"),
                                     ("ok", "بعد اعتمادك"), ("no", "لا تظهر")], None),
    "v_rank": ("🏅 العضو يرى ترتيبه", [(1, "نعم"), (0, "لا")], None),
    "v_ans": ("📋 العضو يرى الإجابات الصحيحة", [(1, "نعم، بعد الاعتماد"), (0, "لا")], None),
    "v_win": ("📣 إعلان الفائزين في القروب", [(0, "لا يُنشر"), (3, "أول 3"), (10, "أول 10"),
                                          (20, "أول 20"), (50, "الكل (حتى 50)")], (1, 50)),
    "v_show": ("🏷 بجانب اسم الفائز", [("full", "النقاط والوقت"), ("pts", "النقاط فقط"),
                                     ("name", "الاسم فقط")], None),
    "v_pub": ("✅ نشر النتائج", [("ok", "بعد اعتمادك"), ("auto", "تلقائي عند الإغلاق")], None),
}
VISIBILITY = ("v_score", "v_rank", "v_ans", "v_win", "v_show", "v_pub")
STATUS = {"draft": "📝 مسودة", "wait": "🕒 ينتظر موعده", "live": "🔴 جارٍ الآن",
          "check": "⏳ ينتظر اعتمادك", "done": "✅ معتمد"}


def parse_when(text: str, now: float) -> float:
    """22:00 أو 5/1 22:00 أو 2027-01-05 22:00 بتوقيت غرينتش. يرفع ValueError."""
    found = re.fullmatch(r"(?:(\d+(?:[-/]\d+){1,2})\s+)?(\d{1,2}):(\d{2})\s*([صم])?", text.strip())
    if not found:
        raise ValueError(text)
    day, hour, minute, half = found[1], int(found[2]), int(found[3]), found[4]
    if half:
        hour = hour % 12 + (12 if half == "م" else 0)
    today = datetime.fromtimestamp(now, UTC)
    if day:
        n = [int(x) for x in re.split(r"[-/]", day)]
        d = (date(today.year, n[1], n[0]) if len(n) == 2 else
             date(*n) if n[0] > 31 else date(n[2], n[1], n[0]))
        if len(n) == 2 and d < today.date():
            d = date(d.year + 1, d.month, d.day)
        out = datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC).timestamp()
    else:
        out = today.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
        if out <= now:
            out += 86400
    if out <= now:
        raise ValueError("past")
    return out


class QuizAdmin:
    def __init__(self, quiz):
        self.quiz = quiz
        self.app = quiz.app

    @property
    def store(self):
        return self.app.store

    def _save(self):
        self.store.mark_dirty()

    @staticmethod
    def value(s: dict, key: str) -> str:
        names = {str(v): label for v, label in OPTIONS[key][1]}
        unit = {"n": "", "sec": " ثانية", "dur": " دقيقة", "join": " دقيقة", "frz": " ساعة", "v_win": ""}.get(key, "")
        now = s.get(key, 0)
        return names.get(str(now), f"{now}{unit}")

    # ---------------------------------------------------------------- pages

    def menu(self, toast: str | None = None) -> Reply:
        quiz = self.quiz
        self.quiz.bank.load()
        with self.store.lock:
            now = [q for q in quiz.quizzes.values() if q["st"] in ("draft", "wait", "live", "check")]
            old = sum(1 for q in quiz.quizzes.values() if q["st"] == "done")
            tpl = list(quiz.state.get("tpl") or {})
        free = len(quiz.bank.free())
        rows = [[btn("➕ اختبار جديد", "qz:new", GREEN)]]
        rows += [[btn(f"{STATUS[q['st']].split()[0]} {q['s']['name'][:35]} · WX-{q['c']}", f"qz:{q['c']}")]
                 for q in sorted(now, key=lambda q: q["at"] or 0)]
        rows += [[btn(f"📂 قالب: {name[:35]}", f"qz:tpl:{i}")] for i, name in enumerate(tpl)]
        rows += [[btn(f"🏁 السابقة ({old})", "qz:old"), btn("🏆 الترتيب العام", "qz:bd:30")],
                 [btn(f"📚 المكتبة ({free} متاح)", "qz:lib")]]
        return Reply("🧠 إدارة الاختبارات\n\n" + ("اختر 👇" if free else
                     "⚠️ المكتبة فارغة. أرسل لي ملف الأسئلة quiz_bank.json هنا في المحادثة."),
                     kb(rows), toast)

    def page(self, code: str, toast: str | None = None) -> Reply:
        q = self.quiz.quizzes.get(code)
        if not q:
            return self.menu("هذا الاختبار لم يعد موجودًا")
        return {"draft": self._draft, "wait": self._waiting, "live": self._live}.get(
            q["st"], self._finished)(q, toast)

    def _summary(self, q: dict) -> str:
        from bot.quiz import duration, secs_label
        s = q["s"]
        cats = "، ".join(CATS[c] for c in s["cats"]) or "كل المجالات"
        lines = [f"🔢 الأسئلة: {s['n']} · ⏱ {s['sec']} ثانية لكل سؤال",
                 f"🎛 {self.value(s, 'mode')}", f"⌛ المدة: {secs_label(duration(s))} ({'ثابتة' if s['dur'] else 'مرتبطة بوقت الأسئلة'})",
                 f"🚪 باب الدخول: {'يُغلق بعد ' if s['join'] else ''}{self.value(s, 'join')}",
                 f"📚 {cats}", f"📊 الصعوبة: {self.value(s, 'lvl')}", f"👥 {self.value(s, 'who')}",
                 f"🧊 تجميد المشاركين: {self.value(s, 'frz')}"]
        if s["mode"] != "sync":
            lines.append(f"🔀 أسئلة مختلفة لكل عضو: {'نعم' if s['diff'] else 'لا'}")
        return "\n".join(lines)

    def _draft(self, q: dict, toast=None) -> Reply:
        c, sync = q["c"], q["s"]["mode"] == "sync"
        opt = lambda key: btn(re.split(" بالدقائق| بالساعات| يُغلق", OPTIONS[key][0])[0], f"qz:{c}:s:{key}")
        return Reply(
            f"📝 {q['s']['name']}\n\n{self._summary(q)}\n\nاضغط على أي إعداد لتغييره، ثم حدد الموعد 👇", kb([
                [btn("✏️ الاسم", f"qz:{c}:w:name"), opt("n")],
                [opt("sec"), opt("mode")],
                [opt("dur"), opt("join")],
                [btn("📚 المجالات", f"qz:{c}:cats"), opt("lvl")],
                [opt("who"), btn("👁 ظهور النتائج", f"qz:{c}:vis")],
                [opt("frz")] if sync else [opt("frz"), opt("diff")],
                [btn("🛡 حماية قصوى", f"qz:{c}:max", BLUE), btn("💾 حفظ كقالب", f"qz:{c}:tpl")],
                [btn("📅 حدد الموعد", f"qz:{c}:time", GREEN)],
                [btn("🗑 حذف", f"qz:{c}:del", RED), btn("⬅️ رجوع", "qz")]]), toast)

    def _waiting(self, q: dict, toast=None) -> Reply:
        from bot.quiz import when_label
        c = q["c"]
        return Reply(
            f"🕒 {q['s']['name']}\n\n📅 {when_label(q['at'])}\n🔑 الكود: WX-{c}\n🔗 {self.quiz.link(c)}\n"
            f"🔔 المسجلون: {len(q['m'])}\n\n{self._summary(q)}", kb([
                [btn("📣 نشر الإعلان في القروبات", f"qz:{c}:gr", GREEN)],
                [btn("👁 ظهور النتائج", f"qz:{c}:vis"), btn("📅 تغيير الموعد", f"qz:{c}:time")],
                [btn("📝 تعديل الإعدادات", f"qz:{c}:edit"), btn("🔄 تحديث", f"qz:{c}")],
                [btn("✖️ إلغاء الاختبار", f"qz:{c}:del", RED), btn("⬅️ رجوع", "qz")]]), toast)

    def _live(self, q: dict, toast=None) -> Reply:
        from bot.quiz import secs_label
        c, s, m = q["c"], q["s"], list(q["m"].values())
        left = max(0, q["end"] - time.time())
        rows = [[btn("🔄 تحديث", f"qz:{c}", BLUE)],
                [btn("👥 المشاركون", f"qz:{c}:res:0"), btn("👁 ظهور النتائج", f"qz:{c}:vis")]]
        if s["mode"] != "sync":
            rows.append([btn("➕ مدّد 5 دقائق", f"qz:{c}:ext")])
        rows.append([btn("⏹ إنهاء الآن", f"qz:{c}:stop", RED), btn("⬅️ رجوع", "qz")])
        return Reply(
            f"🔴 {s['name']}\n\n⏳ الباقي: {secs_label(left)}\n"
            f"👥 دخلوا: {sum(1 for x in m if x['i'] >= 0)} · أجابوا: "
            f"{sum(1 for x in m if any(a >= 0 for a in x['a']))} · أنهوا: {sum(1 for x in m if x['f'])}\n"
            f"🔑 الكود: WX-{c}", kb(rows), toast)

    def _finished(self, q: dict, toast=None) -> Reply:
        from bot.quiz import when_label
        quiz, c = self.quiz, q["c"]
        rows, odd = quiz.results(q), quiz.suspects(q)
        lines = [f"🏁 {q['s']['name']}", "", f"📅 {when_label(q['at'])}", f"الحالة: {STATUS[q['st']]}",
                 f"👥 المشاركون: {len(rows)}"]
        if rows:
            lines.append(f"📊 متوسط النقاط: {sum(r['score'] for r in rows) / len(rows):.1f} من {rows[0]['total']}")
            lines += [""] + [f"{MEDALS[i]} {r['n'][:30]}: {points_label(r['score'])}"
                             for i, r in enumerate(rows[:3])]
        if q.get("qs") and rows:
            rate = self._rates(q)
            if rate:
                worst = min(rate, key=lambda qi: rate[qi])
                lines += ["", f"🧗 أصعب سؤال ({rate[worst]:.0%} أجابوه صح):\n{q['qs'][worst][3]}"]
        if odd:
            lines += ["", f"🚨 نتائج تستحق المراجعة: {len(odd)}"]
        check = q["st"] == "check"
        out = [[btn("✅ اعتماد ونشر", f"qz:{c}:ok", GREEN)] if check else []]
        out.append([btn("📊 كل النتائج", f"qz:{c}:res:0"), btn("❓ الأسئلة", f"qz:{c}:qs:0")]
                   if q.get("qs") else [btn("📊 كل النتائج", f"qz:{c}:res:0")])
        if check:
            out.append([btn("👁 ظهور النتائج", f"qz:{c}:vis"), btn("💬 القروبات", f"qz:{c}:gr")])
        elif q["st"] == "done":
            out.append([btn("📣 نشر الفائزين في القروبات", f"qz:{c}:gr")])
            out.append([btn("👁 ظهور النتائج", f"qz:{c}:vis")])
        if q["s"].get("frz"):
            out.append([btn(f"🧊 التجميد: {self.value(q['s'], 'frz')}", f"qz:{c}:s:frz")])
        out.append([btn("💾 حفظ إعداداته كقالب", f"qz:{c}:tpl")])
        out.append([btn("⬅️ رجوع", "qz")])
        return Reply("\n".join(lines), kb(out), toast)

    def _rates(self, q: dict) -> dict[int, float]:
        """نسبة من أجاب صح عن كل سؤال."""
        from bot.quiz import order_of
        seen: dict[int, list] = {}
        for uid, m in q["m"].items():
            if any(a >= 0 for a in m["a"]):
                for k, qi in enumerate(order_of(q, uid)[:len(m["a"])]):
                    seen.setdefault(qi, []).append(m["a"][k] == 0)
        return {qi: sum(v) / len(v) for qi, v in seen.items() if qi not in q["bad"]}

    def _options(self, q: dict, key: str) -> Reply:
        title, options, limits = OPTIONS[key]
        c, cur = q["c"], str(q["s"].get(key, 0))
        known = any(str(v) == cur for v, _ in options)
        rows = [[btn(("✅ " if str(v) == cur else "") + label, f"qz:{c}:v:{key}:{v}")] for v, label in options]
        if limits:
            rows.append([btn("✏️ عدد آخر" if known else f"✅ {cur}", f"qz:{c}:w:{key}")])
        rows.append([btn("⬅️ رجوع", f"qz:{c}:vis" if key in VISIBILITY else f"qz:{c}")])
        notes = {"mode": "«نفس السؤال للجميع» يمنع الاستفادة من جوال ثانٍ أو من صديق سبقك. والخيارات مخلوطة دائمًا.",
                 "join": "من يدخل متأخرًا يخسر الأسئلة التي فاتته.",
                 "dur": "«مرتبطة بوقت الأسئلة»: عدد الأسئلة × وقت السؤال.\nأو اختر مدة ثابتة يُغلق الاختبار عند انتهائها.",
                 "frz": "من يجيب في هذا الاختبار لا يشارك في أي اختبار آخر حتى تنتهي المدة، وتبدأ من إغلاقه.\n"
                        "تستطيع تغييرها أو إلغاءها بعد الاختبار أيضًا."}
        return Reply(f"{title}\n\n{notes.get(key, '')}".strip(), kb(rows))

    def _vis(self, q: dict, toast=None) -> Reply:
        c = q["c"]
        return Reply(
            "👁 ظهور النتائج\n\n" + "\n".join(f"{OPTIONS[k][0]}: {self.value(q['s'], k)}" for k in VISIBILITY)
            + "\n\nالإجابات الصحيحة لا تظهر لأي عضو قبل الإغلاق. وما رآه الأعضاء أو نُشر لا يمكن سحبه.",
            kb([[btn(OPTIONS[k][0], f"qz:{c}:s:{k}")] for k in VISIBILITY] + [[btn("⬅️ رجوع", f"qz:{c}")]]),
            toast)

    def _cats(self, q: dict) -> Reply:
        c, chosen, counts = q["c"], q["s"]["cats"], self.quiz.bank.counts()
        rows = chunk([btn(f"{'✅ ' if k in chosen else ''}{name} ({counts[k][0]})", f"qz:{c}:cat:{k}")
                      for k, name in CATS.items()], 2)
        rows.append([btn(("" if chosen else "✅ ") + "كل المجالات", f"qz:{c}:cat:all")])
        rows.append([btn("⬅️ رجوع", f"qz:{c}")])
        return Reply("📚 اختر المجالات\n\nالرقم هو عدد الأسئلة المتاحة في كل مجال.", kb(rows))

    def _time(self, q: dict) -> Reply:
        c = q["c"]
        return Reply("📅 متى يبدأ الاختبار؟", kb([
            [btn("▶️ بعد دقيقة", f"qz:{c}:t:1"), btn("بعد 10 دقائق", f"qz:{c}:t:10")],
            [btn("بعد ساعة", f"qz:{c}:t:60"), btn("غدًا بنفس الوقت", f"qz:{c}:t:1440")],
            [btn("✏️ اكتب الموعد", f"qz:{c}:w:time", BLUE)], [btn("⬅️ رجوع", f"qz:{c}")]]))

    def _confirm(self, q: dict, at: float) -> Reply:
        """ملخص الاختبار وتنبيهاته قبل تثبيت الموعد."""
        from bot.quiz import duration, fit, secs_label, when_label
        s, warn = q["s"], []
        if not fit(s):
            return Reply("❌ مدة الاختبار أقصر من وقت سؤال واحد. زد المدة أو قلل وقت السؤال.",
                         kb([[btn("⬅️ رجوع", f"qz:{q['c']}")]]))
        if fit(s) < s["n"]:
            warn.append(f"⚠️ المدة تكفي {fit(s)} من {s['n']} سؤالًا، فسأجعل عدد الأسئلة {fit(s)}.")
        elif s["mode"] == "sync" and s["dur"] * 60 > duration(s):
            warn.append(f"⚠️ الأسئلة تنتهي بعد {secs_label(duration(s))}، فيُغلق الاختبار قبل المدة التي حددتها.")
        need = fit(s) * (2 if s["diff"] and s["mode"] != "sync" else 1)
        self.quiz.bank.load()
        free = len(self.quiz.bank.free(s["cats"], None if s["lvl"] == "mix" else int(s["lvl"])))
        c = q["c"]
        if free < need:
            return Reply(f"❌ المتاح في المكتبة {free} سؤالًا بهذه الإعدادات، والمطلوب {need}.\n"
                         "قلل العدد، أو اختر مجالات أكثر، أو أضف أسئلة.", kb([[btn("⬅️ رجوع", f"qz:{c}")]]))
        start = datetime.fromtimestamp(at, UTC)
        end = start + timedelta(seconds=duration(s))
        for ev in self.app.alarm.events:
            for t in self.app.alarm._occurrences(ev, start):
                if t < end and start < t + ev["dur"] and duration(s) < 7200:
                    warn.append(f"⚠️ يتعارض مع {ev['name']} ({clock(t)} – {clock(t + ev['dur'])}).")
        if s["mode"] != "sync" and duration(s) < s["n"] * s["sec"]:
            warn.append("⚠️ المدة لا تكفي كل الأسئلة بوقتها الكامل.")
        if s["join"] and s["join"] * 60 >= duration(s):
            warn.append("⚠️ باب الدخول يبقى مفتوحًا حتى نهاية الاختبار.")
        text = f"📅 {s['name']}\n\n{when_label(at)}\n🏁 ينتهي: {clock(end)}\n\n{self._summary(q)}"
        return Reply(text + ("\n\n" + "\n".join(warn) if warn else "") + "\n\nأثبّت هذا الموعد؟", kb([
            [btn("✅ نعم، ثبّته", f"qz:{c}:go:{int(at)}", GREEN), btn("✖️ لا", f"qz:{c}:time")]]))

    def _groups(self, q: dict, toast=None) -> Reply:
        c = q["c"]
        rows = [[btn(("✅ " if gid in q["gr"] else "▫️ ") + g.get("title", "")[:40], f"qz:{c}:g:{gid}")]
                for gid, g in self.store.groups().items()]
        if q["st"] == "wait" and q["gr"]:
            rows.append([btn("📣 انشر الإعلان الآن", f"qz:{c}:post", GREEN)])
        if q["st"] == "done" and q["gr"]:
            rows.append([btn("📣 انشر الفائزين الآن", f"qz:{c}:win", GREEN)])
        rows.append([btn("⬅️ رجوع", f"qz:{c}")])
        return Reply("💬 اختر القروبات\n\nفيها يُنشر الإعلان والتذكير والفائزون. "
                     "ولا يُنشر شيء في قروب غير مختار.", kb(rows), toast)

    def _results(self, q: dict, page: int) -> Reply:
        from bot.quiz import secs_label
        quiz, c = self.quiz, q["c"]
        rows, odd = quiz.results(q, everyone=True), quiz.suspects(q)
        pages = chunk(rows, PAGE) or [[]]
        page = min(page, len(pages) - 1)
        lines, place = [f"📊 نتائج «{q['s']['name']}» ({len(rows)})"], 0
        ranks = {r["id"]: i + 1 for i, r in enumerate(quiz.results(q))}
        for k, r in enumerate(pages[page], page * PAGE):
            place = ranks.get(r["id"])
            tag = "🚫 مستبعد" if r.get("x") else "👑 مشرف" if r.get("ad") else f"ترتيبه {place}"
            lines.append(f"{k + 1}. {r['n'][:30]}" + (f" (@{r['u']})" if r["u"] else "")
                         + f": {r['score']} من {r['total']} · {secs_label(r['t'] / 10)} · {tag}"
                         + (f"\n   🚨 {odd[r['id']]}" if r["id"] in odd else ""))
        if not rows:
            lines.append("لا توجد إجابات بعد.")
        nav = [btn("◀️ السابق", f"qz:{c}:res:{page - 1}")] if page else []
        if page < len(pages) - 1:
            nav.append(btn("▶️ التالي", f"qz:{c}:res:{page + 1}"))
        manage = [btn("👤 إدارة مشارك", f"qz:{c}:w:who")] if rows and "res" not in q else []
        return Reply("\n\n".join(lines), kb([nav, manage, [btn("⬅️ رجوع", f"qz:{c}")]]))

    def _member(self, q: dict, uid: str, toast=None) -> Reply:
        c, m = q["c"], q["m"][uid]
        rows = [[btn("↩️ إرجاعه للترتيب", f"qz:{c}:mx:{uid}", GREEN) if m.get("x")
                 else btn("🚫 استبعاده", f"qz:{c}:mx:{uid}", RED)]]
        if q["st"] == "live" and q["s"]["mode"] != "sync":
            rows.append([btn("🔄 السماح بإعادة المحاولة", f"qz:{c}:mr:{uid}")])
        rows.append([btn("⬅️ النتائج", f"qz:{c}:res:0")])
        flag = self.quiz.suspects(q).get(uid)
        return Reply(f"👤 {m['n']}" + (f" (@{m['u']})" if m["u"] else "") + f"\n\n{self.quiz.score_line(q, uid)}"
                     + ("\n🚫 مستبعد من الترتيب" if m.get("x") else "") + (f"\n🚨 {flag}" if flag else ""),
                     kb(rows), toast)

    def _questions(self, q: dict, page: int, toast=None) -> Reply:
        c, rate = q["c"], self._rates(q)
        pages = chunk(list(enumerate(q["qs"])), 10)
        page = min(page, len(pages) - 1)
        lines = ["❓ أسئلة الاختبار\n\nاضغط رقم سؤال لإلغائه أو إرجاعه، وتُعاد الحسبة تلقائيًا."]
        for qi, (_, cat, lvl, text, answers) in pages[page]:
            mark = " · 🗑 ملغى" if qi in q["bad"] else f" · صح {rate[qi]:.0%}" if qi in rate else ""
            lines.append(f"{qi + 1}. {text}\n✅ {answers[0]}\n{CATS[cat]} · {LEVELS[lvl]}{mark}")
        nav = [btn("◀️ السابق", f"qz:{c}:qs:{page - 1}")] if page else []
        if page < len(pages) - 1:
            nav.append(btn("▶️ التالي", f"qz:{c}:qs:{page + 1}"))
        nums = chunk([btn(("🗑" if qi in q["bad"] else "") + str(qi + 1), f"qz:{c}:bad:{qi}")
                      for qi, _ in pages[page]], 5)
        return Reply("\n\n".join(lines), kb([*nums, nav, [btn("⬅️ رجوع", f"qz:{c}")]]), toast)

    def library(self) -> Reply:
        bank = self.quiz.bank
        bank.load()
        lines = [f"📚 مكتبة الأسئلة: {len(bank.q)} سؤالًا، المتاح {len(bank.free())}", ""]
        lines += [f"{CATS[k]}: {free} متاح من {total}" for k, (free, total) in bank.counts().items()]
        lines += ["", "السؤال المستخدم لا يعود أبدًا.",
                  "لإضافة أسئلة أرسل لي ملف quiz_bank.json هنا في المحادثة."]
        return Reply("\n".join(lines), kb([[btn("⬅️ رجوع", "qz")]]))

    def _old(self) -> Reply:
        quizzes = sorted((q for q in self.quiz.quizzes.values() if q["st"] == "done"),
                         key=lambda q: -q["at"])[:30]
        rows = [[btn(f"🏁 {q['s']['name'][:30]} · {day_label(datetime.fromtimestamp(q['at'], UTC).date())}",
                     f"qz:{q['c']}")] for q in quizzes]
        return Reply("🏁 الاختبارات السابقة" + ("" if rows else "\n\nلا يوجد بعد."),
                     kb(rows + [[btn("⬅️ رجوع", "qz")]]))

    def board_text(self, start: str, end: str, limit: int, public: bool = False, label: str = "") -> str:
        from bot.quiz import secs_label
        rows = self.quiz.board(start, end)
        lines = ["🏆 الترتيب العام للاختبارات" + (f" | {label}" if label else "")]
        for i, r in enumerate(rows[:limit]):
            name = r["n"][:30] + (f" (@{r['u']})" if r["u"] and not public else "")
            lines.append(f"{MEDALS[i] if i < 3 else f'{i + 1}.'} {name}: {points_label(r['score'])}"
                         f" · {r['k']} اختبار · ⏱ {secs_label(r['t'] / 10)}")
        return "\n\n".join(lines if rows else lines + ["لا توجد نتائج معتمدة في هذه المدة."])

    def board(self, start: date, end: date) -> Reply:
        shown = self.quiz.state.get("board")
        return Reply(self.board_text(start.isoformat(), end.isoformat(), 30, label=range_label(start, end)), kb([
            [btn("آخر 7 أيام", "qz:bd:7"), btn("آخر 30 يومًا", "qz:bd:30")],
            [btn("كل الأيام", "qz:bd:3650"), btn("🗓 من تاريخ إلى تاريخ", "qz:bd:c")],
            [btn("👁 ظاهر للأعضاء: " + ("✅" if shown else "❌"), "qz:bd:pub")],
            [btn("⬅️ رجوع", "qz")]]))

    # -------------------------------------------------------------- actions

    def _new(self, settings: dict | None = None) -> Reply:
        from bot.quiz import DEFAULTS
        code = self.quiz.new_code()
        with self.store.lock:
            self.quiz.quizzes[code] = {
                "c": code, "st": "draft", "s": {**DEFAULTS, "cats": [], **(settings or {})}, "at": 0,
                "end": 0, "made": time.time(), "qs": [], "m": {}, "gr": [], "posts": {}, "rm": [], "bad": []}
            self._save()
        return self.page(code)

    def _set(self, q: dict, key: str, value) -> Reply:
        """يحفظ إعدادًا. إعدادات الأسئلة والوقت تُقفل بعد البدء، وظهور النتائج مفتوح دائمًا."""
        if key not in (*VISIBILITY, "frz") and q["st"] != "draft":
            return self.page(q["c"], "لا يمكن تغيير هذا الآن")
        with self.store.lock:
            q["s"][key] = value
            if key == "dur" and value and q["s"]["mode"] != "sync":
                q["s"]["join"] = 0  # مدة طويلة: الدخول مفتوح حتى النهاية
            self._save()
        return self._vis(q, "✅ تم الحفظ") if key in VISIBILITY else self.page(q["c"], "✅ تم الحفظ")

    def _ask(self, ctx, q: dict, key: str) -> Reply:
        self.app.pending[ctx.chat_id] = {"act": "quiz", "code": q["c"], "key": key}
        ctx.send({"name": "✏️ اكتب اسم الاختبار (حتى 60 حرفًا).\nللإلغاء: /cancel", "time": TIME_HELP,
                  "who": "👤 اكتب يوزر المشارك مثل @ahmad، أو رقمه في القائمة.\nللإلغاء: /cancel"}.get(key)
                 or "{}\n\n✏️ اكتب رقمًا من {} إلى {}.\nللإلغاء: /cancel".format(OPTIONS[key][0], *OPTIONS[key][2]))
        return Reply(toast="✏️ اكتب الآن")

    def on_text(self, ctx, text: str, state: dict):
        """المدير كتب قيمة طلبناها منه."""
        key = state["key"]
        if key == "range":
            try:
                reply = self.board(*parse_range(text, datetime.fromtimestamp(time.time(), UTC).date()))
            except ValueError:
                reply = Reply("❌ لم أفهم التاريخ. افتح الترتيب العام من /quiz وحاول مرة أخرى.")
            ctx.send(reply.text, reply.markup)
            return
        q, text = self.quiz.quizzes.get(state["code"]), text.strip()
        if not q:
            ctx.send("❌ هذا الاختبار لم يعد موجودًا.")
            return
        reply = None
        if key == "name" and 0 < len(text) <= 60:
            reply = self._set(q, "name", " ".join(text.split()))
        elif key == "time":
            try:
                reply = self._confirm(q, parse_when(text, time.time()))
            except ValueError:
                pass
        elif key == "who":
            rows = self.quiz.results(q, everyone=True)
            uid = next((r["id"] for k, r in enumerate(rows) if text == str(k + 1)
                        or (r["u"] and r["u"].lower() == text.lstrip("@").lower())), None)
            reply = self._member(q, uid) if uid else None
        elif key in OPTIONS and text.isdecimal() and OPTIONS[key][2][0] <= int(text) <= OPTIONS[key][2][1]:
            reply = self._set(q, key, int(text))
        if reply:
            ctx.send(reply.text, reply.markup)
        else:
            ctx.send("❌ لم أفهم.")
            self._ask(ctx, q, key)

    def on_callback(self, ctx, parts: list[str]) -> Reply:
        if not ctx.is_admin:
            raise ValueError("not an admin")
        quiz, act = self.quiz, parts[1] if len(parts) > 1 else ""
        if not self.store.ready:
            return Reply(toast="⏳ أحمّل البيانات، حاول بعد دقيقة", alert=True)
        if act == "":
            return self.menu()
        if act == "new":
            return self._new(quiz.state.get("last"))
        if act == "tpl":
            name = list(quiz.state["tpl"])[int(parts[2])]
            if len(parts) > 3:
                with self.store.lock:
                    del quiz.state["tpl"][name]
                    self._save()
                return self.menu("🗑 حُذف القالب")
            return Reply(f"📂 القالب: {name}", kb([
                [btn("➕ اختبار جديد منه", f"qz:use:{parts[2]}", GREEN)],
                [btn("🗑 حذف القالب", f"qz:tpl:{parts[2]}:del", RED), btn("⬅️ رجوع", "qz")]]))
        if act == "use":
            return self._new(dict(list(quiz.state["tpl"].values())[int(parts[2])]))
        if act == "old":
            return self._old()
        if act == "lib":
            return self.library()
        if act == "bd":
            today = datetime.fromtimestamp(time.time(), UTC).date()
            if parts[2] == "c":
                self.app.pending[ctx.chat_id] = {"act": "quiz", "key": "range"}
                ctx.send("🗓 اكتب المدة، مثل:\n1/1 31/1\nللإلغاء: /cancel")
                return Reply(toast="🗓 اكتب المدة")
            if parts[2] == "pub":
                with self.store.lock:
                    quiz.state["board"] = not quiz.state.get("board")
                    self._save()
            days = int(parts[2]) if parts[2].isdecimal() else 30
            first = today - timedelta(days=days - 1)
            if days > 365:
                done = [x["at"] for x in quiz.quizzes.values() if x["st"] == "done"]
                first = datetime.fromtimestamp(min(done), UTC).date() if done else today
            return self.board(first, today)
        code, q = act, quiz.quizzes.get(act)
        if not q:
            return self.menu("هذا الاختبار لم يعد موجودًا")
        act, arg = parts[2] if len(parts) > 2 else "", parts[3] if len(parts) > 3 else ""
        return self._quiz_action(ctx, code, q, act, arg, parts)

    def _quiz_action(self, ctx, code: str, q: dict, act: str, arg: str, parts: list[str]) -> Reply:
        from bot.quiz import DEFAULTS, fit, when_label
        quiz, st = self.quiz, q["st"]
        if act == "":
            return self.page(code)
        if act == "s":
            return self._options(q, arg)
        if act == "v":
            value = next(v for v, _ in OPTIONS[arg][1] if str(v) == parts[4])
            return self._set(q, arg, value)
        if act == "w":
            if arg not in (*OPTIONS, "name", "time", "who"):
                raise ValueError(arg)
            return self._ask(ctx, q, arg)
        if act == "vis":
            return self._vis(q)
        if act == "cats":
            return self._cats(q)
        if act == "cat" and st == "draft":
            with self.store.lock:
                chosen = q["s"]["cats"]
                q["s"]["cats"] = [] if arg == "all" else sorted({*chosen} ^ {arg} & CATS.keys())
                self._save()
            return self._cats(q)
        if act == "max" and st == "draft":
            with self.store.lock:
                q["s"].update(mode="sync", join=1, who="group", sec=min(q["s"]["sec"], 20))
                self._save()
            return self.page(code, "🛡 نفس السؤال للجميع، والدخول يُغلق بعد دقيقة")
        if act == "tpl":
            with self.store.lock:
                quiz.state.setdefault("tpl", {})[q["s"]["name"]] = {k: q["s"][k] for k in DEFAULTS}
                self._save()
            return self.page(code, "💾 حُفظ القالب باسم الاختبار")
        if act == "time" and st in ("draft", "wait"):
            return self._time(q)
        if act == "t" and st in ("draft", "wait"):
            return self._confirm(q, time.time() + int(arg) * 60)
        if act == "go" and st in ("draft", "wait"):
            with self.store.lock:
                q["s"]["n"] = fit(q["s"]) or q["s"]["n"]
                q.update(st="wait", at=max(int(arg), time.time() + 20), made=time.time(), rm=[])
                quiz.state["last"] = {k: q["s"][k] for k in DEFAULTS}
                self._save()
            quiz.tell(q, f"📅 موعد «{q['s']['name']}» الجديد: {when_label(q['at'])}\nتسجيلك محفوظ ✅")
            return self.page(code, "✅ ثُبّت الموعد")
        if act == "edit" and st == "wait":
            with self.store.lock:
                q["st"] = "draft"
                self._save()
            return self.page(code, "عدّل ثم ثبّت الموعد من جديد")
        if act == "gr":
            return self._groups(q)
        if act == "g":
            gid = int(arg)
            with self.store.lock:
                q["gr"] = [g for g in q["gr"] if g != gid] if gid in q["gr"] else [*q["gr"], gid]
                self._save()
            return self._groups(q)
        if act == "post" and st == "wait":
            quiz.post(code, quiz.invite_text(q) + "\n\nسجّل الآن، وسأذكّرك قبل الموعد 👇", "🔔 سجّلني وذكّرني")
            return self._groups(q, f"📣 نُشر في {len(q['posts'])} من {len(q['gr'])}")
        if act == "win" and st == "done":
            return self._groups(q, f"📣 نُشر في {quiz.publish(code)} من {len(q['gr'])}")
        if act == "del" and st in ("draft", "wait"):
            return Reply(f"🗑 أحذف «{q['s']['name']}»؟\nلم تُستهلك أسئلته، وتبقى في المكتبة.", kb([
                [btn("نعم، احذفه", f"qz:{code}:dely", RED), btn("✖️ لا", f"qz:{code}")]]))
        if act == "dely" and st in ("draft", "wait"):
            quiz.unpost(code)
            quiz.tell(q, f"✖️ أُلغي «{q['s']['name']}». نراك في الاختبار القادم 🌟")
            with self.store.lock:
                del quiz.quizzes[code]
                self._save()
            return self.menu("🗑 حُذف الاختبار")
        if act == "ext" and st == "live" and q["s"]["mode"] != "sync":
            with self.store.lock:
                q["end"] += 300
                self._save()
            return self.page(code, "➕ مُدّد 5 دقائق")
        if act == "stop" and st == "live":
            return Reply("⏹ أنهي الاختبار الآن للجميع؟\nتُحسب الإجابات التي وصلت فقط.", kb([
                [btn("نعم، أنهِه", f"qz:{code}:stopy", RED), btn("✖️ لا", f"qz:{code}")]]))
        if act == "stopy" and st == "live":
            q["stop"] = 1  # يغلقه المحرك خلال لحظة، بعد آخر رسالة قيد الإرسال
            return Reply("⏹ انتهى الاختبار. النتائج تصلك الآن 👇")
        if act == "res":
            return self._results(q, int(arg))
        if act == "mx":
            with self.store.lock:
                q["m"][arg]["x"] = 0 if q["m"][arg].get("x") else 1
                self._save()
            return self._member(q, arg, "✅ تم")
        if act == "mr" and st == "live" and q["s"]["mode"] != "sync":
            with self.store.lock:
                m = q["m"][arg]
                m.update(i=-1, nx=0, a=[], t=[], mid=None, f=0, r=m.get("r", 0) + 1)
                self._save()
            self.app.run(lambda: self._notify_retry(code, int(arg)))
            return self._member(q, arg, "🔄 يستطيع البدء من جديد")
        if act == "qs":
            return self._questions(q, int(arg))
        if act == "bad" and st in ("check", "done"):
            qi = int(arg)
            q["qs"][qi]  # رقم غير موجود: زر قديم
            with self.store.lock:
                q["bad"] = [x for x in q["bad"] if x != qi] if qi in q["bad"] else [*q["bad"], qi]
                self._save()
            return self._questions(q, qi // 10, "✅ أُعيد حساب النتائج")
        if act == "ok" and st == "check":
            s = q["s"]
            odd = len(quiz.suspects(q))
            groups = len(q["gr"])
            lines = ["✅ أعتمد النتائج؟", "", f"👥 تصل النتائج إلى {len(quiz.results(q))} مشاركًا"
                     if s["v_rank"] or s["v_ans"] or s["v_score"] == "ok" else "👥 لا يصل شيء للمشاركين",
                     f"📣 يُنشر {self.value(s, 'v_win')} في {groups} قروب" if s["v_win"] and groups
                     else "📣 لا يُنشر شيء في القروبات"]
            if s["v_win"] and not groups:
                lines.append("⚠️ لم تختر قروبًا. اختره من «القروبات» أولًا إذا أردت النشر.")
            if odd:
                lines.append(f"🚨 توجد {odd} نتائج تستحق المراجعة")
            return Reply("\n".join(lines), kb([[btn("✅ اعتماد", f"qz:{code}:oky", GREEN),
                                                btn("✖️ رجوع", f"qz:{code}")]]))
        if act == "oky" and st == "check":
            quiz.approve(code)
            return self.page(code, "✅ اعتُمدت النتائج")
        return self.page(code, "هذا الزر لم يعد متاحًا")

    def _notify_retry(self, code: str, uid: int):
        try:
            self.app.api.call("sendMessage", chat_id=uid, text="🔄 سمحت لك الإدارة بإعادة الاختبار من البداية.",
                              reply_markup=kb([[btn("▶️ ابدأ", f"z:j:{code}", GREEN)]]))
        except Exception as e:
            print("quiz: retry notice failed:", e, flush=True)
