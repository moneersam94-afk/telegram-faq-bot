"""الاختبارات داخل محادثة البوت: المحرك الزمني، وتجربة العضو، والنتائج. الإدارة في quiz_admin.py

الاختبار سجل واحد في التخزين: data["quiz"]["list"][الكود]
  st: draft مسودة، wait ينتظر موعده، live جارٍ، check مغلق ينتظر الاعتماد، done معتمد
  s: الإعدادات، at/end: البداية والنهاية، qs: الأسئلة [رقم، مجال، مستوى، نص، خيارات (الأول صحيح)]
  m: المشاركون {المعرّف: {n, u, i: رقم السؤال الحالي، nx: موعد السؤال التالي، at: وقت الإرسال،
     a: الإجابات (0 صحيح، 1-3 خطأ، -1 بلا إجابة)، t: أزمنتها بعُشر الثانية، mid، f: انتهى، x: مستبعد}}
"""

from __future__ import annotations

import html
import random
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from bot.activity import MEDALS, points_label
from bot.alarm import clock, date_label
from bot.quizbank import CATS, Bank
from bot.telegram import TelegramError, send_many
from bot.ui import BLUE, GREEN, RED, Reply, btn, chunk, kb, url_btn

UTC = timezone.utc
CODE_RE = re.compile(r"^(?:WX[-_ ]?)?([2-9A-HJKMNP-TV-Z]{4})$", re.I)
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
DEFAULTS = {"name": "اختبار ويلث إكسل", "n": 20, "sec": 20, "mode": "sync", "dur": 0, "join": 2,
            "cats": [], "lvl": "mix", "who": "group", "diff": 0, "frz": 0, "v_score": "end", "v_rank": 1,
            "v_ans": 1, "v_win": 10, "v_show": "full", "v_pub": "ok"}
WORKERS = 8
PACE = 0.04          # بين طلبات الاختبار (حد تلجرام ≈ 30 في الثانية)
MAX_LAG = 3          # ثوانٍ: تأخر إرسال مقبول قبل أن نؤخر السؤال التالي لهذا العضو
GRACE = 1            # ثوانٍ: نقبل إجابة ضُغطت في آخر لحظة ووصلت متأخرة
LOST_AFTER = 900     # توقف السيرفر أكثر من هذا أثناء الاختبار يغلقه
DETAILS_DAYS = 30    # بعدها تبقى النقاط فقط
PUBLISH_MAX = 50
LOW_STOCK = 100


def gmt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def when_label(ts: float) -> str:
    return f"{date_label(gmt(ts))}، {clock(gmt(ts))} بتوقيت غرينتش"


def secs_label(sec: float) -> str:
    m, s = divmod(int(round(sec)), 60)
    h, m = divmod(m, 60)
    return " و".join(p for p in (f"{h} س" if h else "", f"{m} د" if m else "",
                                 f"{s} ث" if s else "") if p) or "0 ث"


def fit(s: dict) -> int:
    """عدد الأسئلة التي تكفيها المدة الثابتة في «نفس السؤال للجميع»."""
    return min(s["n"], s["dur"] * 60 // s["sec"]) if s["mode"] == "sync" and s["dur"] else s["n"]


def duration(s: dict) -> int:
    """مدة الاختبار بالثواني."""
    total = fit(s) * s["sec"]
    return total if s["mode"] == "sync" else s["dur"] * 60 or total + 60


def order_of(q: dict, uid: str) -> list[int]:
    """أرقام أسئلة هذا العضو بترتيبه. في «نفس السؤال للجميع» الترتيب واحد."""
    n = q["s"]["n"]
    if q["s"]["mode"] == "sync":
        return list(range(n))
    rng = random.Random(f"{q['seed']}:{uid}:{q['m'].get(uid, {}).get('r', 0)}")
    half = len(q["qs"]) > n  # لكل سؤال بديل بنفس المستوى
    out = [k + n * rng.randrange(2) if half else k for k in range(n)]
    rng.shuffle(out)
    return out


def options_of(q: dict, uid: str, qi: int) -> list[int]:
    """ترتيب الخيارات المعروض لهذا العضو (أرقامها الأصلية، 0 هو الصحيح)."""
    return random.Random(f"{q['seed']}:{uid}:{q['qs'][qi][0]}").sample(range(4), 4)


class Quiz:
    def __init__(self, app):
        from bot.quiz_admin import QuizAdmin
        self.app = app
        self.bank = Bank(app)
        self.admin = QuizAdmin(self)
        self._pool: ThreadPoolExecutor | None = None  # بدونه (الاختبارات البرمجية) ننفّذ مباشرة
        self._busy: set = set()
        self._waiting = 0
        self._slot = 0.0
        self._slot_lock = threading.Lock()
        self._resumed = False

    # ---------------------------------------------------------------- state

    @property
    def store(self):
        return self.app.store

    @property
    def state(self) -> dict:
        return self.store.data["quiz"]

    @property
    def quizzes(self) -> dict:
        return self.state.setdefault("list", {})

    def get(self, code: str) -> dict:
        return self.quizzes[code]

    def upcoming(self) -> list[dict]:
        with self.store.lock:
            return sorted((q for q in self.quizzes.values() if q["st"] in ("wait", "live")),
                          key=lambda q: q["at"])

    def link(self, code: str) -> str:
        return f"https://t.me/{self.app.me.get('username', '')}?start=quiz_{code}"

    def new_code(self) -> str:
        while True:
            code = "".join(random.SystemRandom().choice(ALPHABET) for _ in range(4))
            if code not in self.quizzes:
                return code

    # --------------------------------------------------------------- engine

    def run_forever(self):
        self._pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="quiz")
        pruned = 0.0
        while True:
            live = False
            try:
                if self.store.ready:
                    self.step(time.time())
                    live = any(q["st"] == "live" for q in list(self.quizzes.values()))
                    if time.time() - pruned > 3600:
                        pruned = time.time()
                        self.prune(pruned)
            except Exception:
                traceback.print_exc()
            time.sleep(0.2 if live else 1)

    def _submit(self, job):
        """ينفّذ طلبًا لتلجرام في الخلفية مع توزيع الطلبات على الثانية."""
        if not self._pool:
            job()
            return
        with self._slot_lock:
            self._waiting += 1

        def run():
            try:
                with self._slot_lock:
                    self._slot = max(self._slot + PACE, time.time())
                    wait = self._slot - time.time()
                if wait > 0:
                    time.sleep(wait)
                job()
            except Exception:
                traceback.print_exc()
            finally:
                with self._slot_lock:
                    self._waiting -= 1

        self._pool.submit(run)

    def step(self, now: float):
        """نبضة المحرك: يبدأ ما حان موعده، وينقل كل عضو لسؤاله التالي، ويغلق ما انتهى."""
        jobs = []
        with self.store.lock:
            if not self._resumed:
                self._resumed = True
                self._resume(now)
            for code, q in list(self.quizzes.items()):
                if q["st"] == "wait":
                    if now >= q["at"]:
                        jobs.append(lambda c=code: self._start(c, now))
                    else:
                        self._remind(code, q, now)
                elif q["st"] == "live" and q.get("stop"):  # أنهاه المدير
                    if not any(b[0] == code for b in list(self._busy)):
                        jobs.append(lambda c=code: self.close(c))
                elif q["st"] == "live":
                    q["beat"] = now
                    for uid, m in q["m"].items():
                        if not m["f"] and m["nx"] and m["nx"] <= now and (code, uid) not in self._busy:
                            self._advance(code, q, uid, m, now)
                    left = any(not m["f"] and m["nx"] for m in q["m"].values())
                    over = now >= q["end"] + (0 if q["s"]["mode"] != "sync" else MAX_LAG)
                    if over and (not left or now > q["end"] + 60) and not any(
                            b[0] == code for b in list(self._busy)):
                        jobs.append(lambda c=code: self.close(c))
                    elif q["end"] - q["at"] >= 3600 and q["end"] - 600 <= now < q["end"] - 300:
                        self._once(q, "end", lambda c=code, x=q: self.post(
                            c, f"⏳ بقيت 10 دقائق على إغلاق «{html.escape(x['s']['name'])}»!",
                            "▶️ ادخل الاختبار"))
        for job in jobs:
            job()

    def _once(self, q: dict, key: str, job):
        if key not in q["rm"]:
            q["rm"].append(key)
            self.store.mark_dirty()
            self.app.run(job)

    def _resume(self, now: float):
        """بعد إعادة التشغيل: الاختبار الجاري يكمل من مكانه، ومدة التوقف تُضاف لوقته."""
        for code, q in self.quizzes.items():
            q["s"] = {**DEFAULTS, **q["s"]}  # اختبار أُنشئ قبل إضافة إعداد جديد
            if q["st"] == "live":
                gap = now - q.get("beat", now)
                if gap > LOST_AFTER:
                    q["end"] = now - 61
                    for m in q["m"].values():
                        m["f"] = 1
                    self.app.run(lambda n=q["s"]["name"]: self.app.groups.notify_admins(
                        f"⚠️ توقف السيرفر أثناء «{n}» أكثر من 15 دقيقة، فأغلقته بما وصل من إجابات. "
                        "راجع النتائج قبل اعتمادها."))
                elif gap > 3:
                    shift = gap + 3
                    q["at"] += shift
                    q["end"] += shift
                    for m in q["m"].values():
                        if m["nx"]:
                            m["nx"] += shift
            elif q["st"] == "wait" and now - q["at"] > LOST_AFTER:
                q["st"] = "draft"
                self.app.run(lambda n=q["s"]["name"]: self.app.groups.notify_admins(
                    f"⚠️ كان السيرفر متوقفًا في موعد «{n}»، فلم يبدأ ولم تُستهلك أسئلته. "
                    "حدد له موعدًا جديدًا من /quiz"))

    def _remind(self, code: str, q: dict, now: float):
        for key, before in (("h", 3600), ("m", 600)):
            if q["at"] - before <= now < q["at"] - before / 2 and q["made"] < q["at"] - before - 60:
                label = "ساعة" if key == "h" else "10 دقائق"

                def job(c=code, x=q, label=label):
                    text = f"⏰ بقيت {label} على «{html.escape(x['s']['name'])}»"
                    self.post(c, text + "\n\nسجّل الآن قبل أن يُغلق باب الدخول 👇", "🔔 سجّلني")
                    tail = ("سيصلك أول سؤال هنا تلقائيًا، فكن جاهزًا 💪" if x["s"]["mode"] == "sync"
                            else "سأرسل لك زر البدء في الموعد 💪")
                    send_many(self.app.api, [int(u) for u in list(x["m"])], lambda _: (
                        "sendMessage", {"text": f"{text}\n\n{tail}", "parse_mode": "HTML"}))
                self._once(q, key, job)

    def draw(self, q: dict) -> list:
        """يسحب أسئلة الاختبار من المكتبة ويحرقها. يرفع ValueError إذا لم تكفِ."""
        s, rng = q["s"], random.SystemRandom()
        level = None if s["lvl"] == "mix" else int(s["lvl"])
        ids = self.bank.pick(s["n"], s["cats"], level, rng)
        rng.shuffle(ids)
        if s["diff"] and s["mode"] != "sync":
            spare = self.bank.pick(s["n"], s["cats"], level, rng, skip=set(ids))
            for i in ids[:]:  # بديل لكل سؤال بنفس المستوى
                best = min(spare, key=lambda j: abs(self.bank.q[j][1] - self.bank.q[i][1]))
                spare.remove(best)
                ids.append(best)
        self.state["used"] = (self.state.get("used") or []) + ids
        return [[i, *self.bank.q[i]] for i in ids]

    def _start(self, code: str, now: float):
        ok = self.bank.load()
        with self.store.lock:
            q = self.quizzes.get(code)
            if not q or q["st"] != "wait":
                return
            try:
                if not ok:
                    raise ValueError("لم أستطع تحميل مكتبة الأسئلة")
                q["qs"] = self.draw(q)
            except ValueError as e:
                q["st"] = "draft"
                self.store.mark_dirty()
                why = str(e)
            else:
                why = ""
                late = now - q["at"] > 15
                q["at"] = now + (5 if late else 0)  # تأخر السيرفر: يبدأ الوقت من الآن
                q.update(st="live", end=q["at"] + duration(q["s"]), beat=now,
                         seed=random.SystemRandom().getrandbits(48))
                # من سجّل ثم شارك في اختبار آخر يجمّده
                ice = {u: t for u, m in q["m"].items() if not m.get("ad") and (t := self.frozen(u, code, now))}
                for u in ice:
                    del q["m"][u]
                if q["s"]["mode"] == "sync":
                    for m in q["m"].values():
                        m["nx"] = q["at"]
                self.store.mark_dirty()
                people, left = [int(u) for u in q["m"]], len(self.bank.free())
        if why:
            self.app.groups.notify_admins(f"❌ لم يبدأ «{q['s']['name']}»: {why}.\nعدّله من /quiz")
            return
        print(f"quiz {code}: started, registered {len(people)}", flush=True)
        name = html.escape(q["s"]["name"])

        def announce():
            send_many(self.app.api, [int(u) for u in ice], lambda u: (
                "sendMessage", {"text": self.frozen_text(ice[str(u)])}))
            self.post(code, f"🚀 بدأ «{name}»!\n\nادخل الآن 👇", "▶️ ادخل الاختبار")
            if q["s"]["mode"] != "sync":
                send_many(self.app.api, people, lambda _: ("sendMessage", {
                    "text": f"🚀 بدأ «{q['s']['name']}»!", "reply_markup": kb([[btn(
                        "▶️ ابدأ", f"z:j:{code}", GREEN)]])}))
            if left < LOW_STOCK:
                self.app.groups.notify_admins(
                    f"📚 بقي في مكتبة الأسئلة {left} سؤالًا فقط. جهّز أسئلة جديدة.")
        self.app.run(announce)

    def _advance(self, code: str, q: dict, uid: str, m: dict, now: float):
        """ينقل العضو للسؤال التالي أو ينهي اختباره. يُستدعى داخل القفل."""
        s, sync = q["s"], q["s"]["mode"] == "sync"
        i = m["i"] + 1
        if i >= s["n"] or (not sync and now >= q["end"] - 1):
            self._finish(code, q, uid, m)
            return
        planned = m["nx"]
        m["i"], m["at"] = i, now
        m["a"].append(-1)
        m["t"].append(s["sec"] * 10)
        full = m.pop("cut", s["sec"])  # من دخل في منتصف سؤال له ما بقي منه فقط
        m["nx"] = planned + full if sync else min(now + full, q["end"])
        self.store.mark_dirty()
        text, markup = self.question(code, q, uid, i, round(m["nx"] - now))
        self._busy.add((code, uid))

        def job():
            try:
                sent = self._deliver(uid, m, text, markup)
                done = time.time() if self._pool else now
                with self.store.lock:
                    if not sent:
                        m["f"] = 1  # حظر البوت
                    elif m["i"] == i and m["a"][i] == -1:
                        m["at"] = done
                        m["nx"] = (max(m["nx"], done + full - MAX_LAG) if sync
                                   else min(done + full, q["end"]))
            finally:
                self._busy.discard((code, uid))
        self._submit(job)

    def _deliver(self, uid: str, m: dict, text: str, markup: dict | None) -> bool:
        """يعدّل رسالة الاختبار نفسها، أو يرسلها محمية من النسخ والتحويل. False إذا حُظر البوت."""
        for attempt in range(3):
            params = {"chat_id": int(uid), "text": text, "parse_mode": "HTML"}
            if markup:
                params["reply_markup"] = markup
            try:
                if m.get("mid"):
                    self.app.api.call("editMessageText", message_id=m["mid"], **params)
                else:
                    m["mid"] = self.app.api.call("sendMessage", protect_content=True,
                                                 **params)["message_id"]
                return True
            except TelegramError as e:
                if e.blocked:
                    return False
                if "not modified" in e.description:
                    return True
                if e.retry_after and attempt < 2:
                    time.sleep(min(e.retry_after, 5))
                elif m.get("mid") and "message" in e.description.lower():
                    m["mid"] = None  # حذف العضو الرسالة: نرسل واحدة جديدة
                else:
                    print("quiz: send failed:", e, flush=True)
                    return True
            except OSError as e:
                print("quiz: network:", e, flush=True)
                time.sleep(0.5)
        return True

    def question(self, code: str, q: dict, uid: str, i: int, left: int) -> tuple[str, dict]:
        qi, n = order_of(q, uid)[i], q["s"]["n"]
        _, cat, _, text, answers = q["qs"][qi]
        bar = "▓" * round(10 * (i + 1) / n)
        out = (f"🧠 <b>{html.escape(q['s']['name'])}</b>\nالسؤال {i + 1} من {n} · {CATS[cat]}\n"
               f"{bar:░<10}\n\n<b>{html.escape(text)}</b>\n\n⏱ عندك {left} ثانية")
        return out, self._keyboard(code, q, uid, i)

    def _keyboard(self, code: str, q: dict, uid: str, i: int, chosen: int | None = None) -> dict:
        qi = order_of(q, uid)[i]
        answers = q["qs"][qi][4]
        rows = [btn(("☑️ " if pos == chosen else "") + answers[o], f"z:a:{code}:{i}:{pos}",
                    BLUE if pos == chosen else None)
                for pos, o in enumerate(options_of(q, uid, qi))]
        out = chunk(rows, 2 if max(map(len, answers)) <= 16 else 1)
        if chosen is not None:
            out.append([btn("✅ سُجلت إجابتك، انتظر السؤال التالي", "z:w")])
        return kb(out)

    def _finish(self, code: str, q: dict, uid: str, m: dict):
        m["f"] = 1
        self.store.mark_dirty()
        shown = q["s"]["v_score"]
        lines = [f"🏁 <b>انتهى «{html.escape(q['s']['name'])}»</b>", ""]
        if shown == "end":
            lines += [self.score_line(q, uid), ""]
        later = {"close": "نتيجتك تصلك بعد إغلاق الاختبار.", "ok": "نتيجتك تصلك بعد اعتماد النتائج."}
        if shown in later:
            lines.append(later[shown])
        elif q["s"]["v_rank"] or q["s"]["v_ans"]:
            lines.append("الترتيب والإجابات الصحيحة بعد اعتماد النتائج.")
        lines.append("شكرًا لمشاركتك 🌟")
        text = "\n".join(lines)
        self._busy.add((code, uid))

        def job():
            try:
                self._deliver(uid, m, text, None)
            finally:
                self._busy.discard((code, uid))
        self._submit(job)

    def close(self, code: str):
        with self.store.lock:
            q = self.quizzes[code]
            if q["st"] != "live":
                return
            now = time.time()
            q.update(st="check", end=min(q["end"], now) if self._pool else q["end"])
            for uid, m in q["m"].items():
                if not m["f"] and m["i"] >= 0:
                    self._finish(code, q, uid, m)
                m["f"] = 1
            self.store.mark_dirty()
            rows = self.results(q)
        print(f"quiz {code}: closed, participants {len(rows)}", flush=True)

        def job():
            self.unpost(code)
            if q["s"]["v_score"] == "close":
                send_many(self.app.api, [int(r["id"]) for r in rows], lambda uid: (
                    "sendMessage", {"text": f"🏁 «{q['s']['name']}»\n\n{self.score_line(q, str(uid))}"}))
            if q["s"]["v_pub"] == "auto":
                self.approve(code)
                self.app.groups.notify_admins(f"🏁 أُغلق «{q['s']['name']}» واعتُمدت نتائجه تلقائيًا.",
                                              kb([[btn("📊 عرض النتائج", f"qz:{code}")]]))
            else:
                reply = self.admin.page(code)
                self.app.groups.notify_admins(reply.text, reply.markup)
        self.app.run(job)

    # -------------------------------------------------------------- results

    def score_of(self, q: dict, uid: str) -> tuple[int, int, int]:
        """(النقاط، من كم، مجموع الزمن بعُشر الثانية) بدون الأسئلة الملغاة."""
        m, order = q["m"][uid], order_of(q, uid)
        good = [k for k, qi in enumerate(order) if qi not in q["bad"]]
        full = q["s"]["sec"] * 10
        return (sum(1 for k in good if k < len(m["a"]) and m["a"][k] == 0), len(good),
                sum(m["t"][k] if k < len(m["t"]) else full for k in good))

    def score_line(self, q: dict, uid: str) -> str:
        score, total, t = self.score_of(q, uid)
        return f"🎯 نقاطك: {score} من {total}\n⏱ زمن إجاباتك: {secs_label(t / 10)}"

    def results(self, q: dict, everyone: bool = False) -> list[dict]:
        """المشاركون مرتبين. بدون everyone: بلا المستبعدين والمشرفين. من لم يجب عن شيء لا يظهر."""
        if "res" in q:
            return [dict(zip(("id", "n", "u", "score", "total", "t"), r)) for r in q["res"]]
        out = []
        with self.store.lock:
            for uid, m in q["m"].items():
                if not any(a >= 0 for a in m["a"]) or (not everyone and (m.get("x") or m.get("ad"))):
                    continue
                score, total, t = self.score_of(q, uid)
                out.append({"id": uid, "n": m["n"], "u": m["u"], "score": score, "total": total,
                            "t": t, "x": m.get("x"), "ad": m.get("ad")})
        return sorted(out, key=lambda r: (-r["score"], r["t"], r["id"]))

    def suspects(self, q: dict) -> dict[str, str]:
        """نتائج تستحق المراجعة: سرعة غير طبيعية، أو حسابان بنفس الإجابات حتى الخاطئة."""
        if "res" in q:
            return {}
        picks, out = {}, {}
        for r in self.results(q, everyone=True):
            m, order = q["m"][r["id"]], order_of(q, r["id"])
            right = [t for a, t in zip(m["a"], m["t"]) if a == 0]
            if len(right) >= 8 and r["score"] >= 0.8 * r["total"] and sum(right) / len(right) < 30:
                out[r["id"]] = f"⚡ متوسط إجابته الصحيحة {sum(right) / len(right) / 10:.1f} ث"
            picks[r["id"]] = {order[k]: a for k, a in enumerate(m["a"]) if a >= 0}
        ids = list(picks)
        for x, a in enumerate(ids):
            for b in ids[x + 1:]:
                both = picks[a].keys() & picks[b].keys()
                same = [k for k in both if picks[a][k] == picks[b][k]]
                if len(both) >= 8 and len(same) >= 0.95 * len(both) and \
                        sum(1 for k in same if picks[a][k]) >= 4:
                    out.setdefault(a, f"👯 نفس إجابات {q['m'][b]['n']}")
                    out.setdefault(b, f"👯 نفس إجابات {q['m'][a]['n']}")
        return out

    def winners_text(self, q: dict) -> list[str]:
        s, rows = q["s"], self.results(q)
        limit = min(s["v_win"], PUBLISH_MAX)
        lines = []
        for i, r in enumerate(rows[:limit]):
            place = MEDALS[i] if i < 3 else f"{i + 1}."
            line = f'{place} <a href="tg://user?id={r["id"]}">{html.escape(r["n"][:30])}</a>'
            if s["v_show"] != "name":
                line += f": {points_label(r['score'])}"
            if s["v_show"] == "full":
                line += f" · ⏱ {secs_label(r['t'] / 10)}"
            lines.append(line)
        head = f"🏆 <b>الفائزون في «{html.escape(s['name'])}»</b>"
        tail = f"\n\n👥 المشاركون: {len(rows)}\nمبارك للفائزين، وشكرًا لكل من شارك 👏"
        pages = chunk(lines, 25) or [["لم يشارك أحد هذه المرة."]]
        return [(head + "\n\n" if k == 0 else "") + "\n".join(p) + (tail if k == len(pages) - 1 else "")
                for k, p in enumerate(pages)]

    def approve(self, code: str):
        """يعتمد النتائج: تصل للمشاركين، ويُنشر الفائزون في القروبات المختارة."""
        with self.store.lock:
            q = self.quizzes[code]
            if q["st"] != "check":
                return
            q["st"] = "done"
            self.store.mark_dirty()
            s, rows = q["s"], self.results(q)
        place = {r["id"]: i + 1 for i, r in enumerate(rows)}

        def make(uid):
            lines = [f"🏁 نتائج «{s['name']}»", ""]
            if s["v_score"] != "no":
                lines.append(self.score_line(q, str(uid)))
            if s["v_rank"]:
                lines.append(f"🏅 ترتيبك: {place[str(uid)]} من {len(rows)}")
            params = {"text": "\n".join(lines), "protect_content": True}
            buttons = [[btn("📋 راجع إجاباتك", f"z:rv:{code}:0", BLUE)]] if s["v_ans"] else []
            if self.state.get("board"):
                buttons.append([btn("🏆 الترتيب العام", "z:bd")])
            if buttons:
                params["reply_markup"] = kb(buttons)
            return "sendMessage", params

        def job():
            if s["v_rank"] or s["v_ans"] or s["v_score"] == "ok":
                send_many(self.app.api, [int(r["id"]) for r in rows], make)
            if s["v_win"]:
                self.publish(code)
        self.app.run(job)

    def publish(self, code: str) -> int:
        q, ok = self.get(code), 0
        for gid in q["gr"]:
            try:
                for text in self.winners_text(q):
                    self.app.api.call("sendMessage", chat_id=gid, text=text, parse_mode="HTML")
                ok += 1
            except (TelegramError, OSError) as e:
                print(f"quiz {code}: winners not posted in {gid}: {e}", flush=True)
        return ok

    def board(self, start: str, end: str) -> list[dict]:
        """الترتيب العام: مجموع نقاط الاختبارات المعتمدة بين يومين."""
        total: dict[str, dict] = {}
        with self.store.lock:
            for q in self.quizzes.values():
                if q["st"] == "done" and start <= gmt(q["at"]).date().isoformat() <= end:
                    for r in self.results(q):
                        row = total.setdefault(r["id"], {**r, "score": 0, "t": 0, "k": 0})
                        row["score"] += r["score"]
                        row["t"] += r["t"]
                        row["k"] += 1
        return sorted((r for r in total.values() if r["score"]),
                      key=lambda r: (-r["score"], r["t"], r["id"]))

    def prune(self, now: float):
        """بعد مدة تبقى النقاط فقط، حتى لا يكبر ملف البيانات."""
        with self.store.lock:
            for code, q in list(self.quizzes.items()):
                if q["st"] == "done" and "res" not in q and q["end"] < now - DETAILS_DAYS * 86400:
                    q["res"] = [[r["id"], r["n"], r["u"], r["score"], r["total"], r["t"]]
                                for r in self.results(q)]
                    q["m"], q["qs"] = {}, []
                    self.store.mark_dirty()

    # ---------------------------------------------------------- group posts

    def invite_text(self, q: dict) -> str:
        s = q["s"]
        join = "يُغلق باب الدخول عند انتهاء الاختبار" if not s["join"] else \
            f"يُغلق باب الدخول بعد {secs_label(s['join'] * 60)} من البدء"
        return (f"🧠 <b>{html.escape(s['name'])}</b>\n\n📅 {when_label(q['at'])}\n"
                f"❓ عدد الأسئلة: {s['n']} · ⏱ {s['sec']} ثانية لكل سؤال\n🚪 {join}\n"
                f"🔑 الكود: <code>WX-{q['c']}</code>")

    def post(self, code: str, text: str, label: str):
        """ينشر في القروبات المختارة ويحذف منشور الاختبار السابق فيها."""
        q = self.get(code)
        self.unpost(code)
        for gid in q["gr"]:
            try:
                sent = self.app.api.call("sendMessage", chat_id=gid, text=text, parse_mode="HTML",
                                         reply_markup=kb([[url_btn(label, self.link(code), GREEN)]]))
            except (TelegramError, OSError) as e:
                print(f"quiz {code}: not posted in {gid}: {e}", flush=True)
                continue
            with self.store.lock:
                q["posts"][str(gid)] = sent["message_id"]
                self.store.mark_dirty()

    def unpost(self, code: str):
        q = self.get(code)
        with self.store.lock:
            posts, q["posts"] = q["posts"], {}
            self.store.mark_dirty()
        for gid, mid in posts.items():
            try:
                self.app.api.call("deleteMessage", chat_id=int(gid), message_id=mid)
            except (TelegramError, OSError):
                pass

    # --------------------------------------------------------------- member

    def find_code(self, text: str) -> str | None:
        """كود اختبار كتبه العضو، مثل WX-7K2Q."""
        found = CODE_RE.match(text.strip())
        code = found and found[1].upper()
        q = code and self.quizzes.get(code)
        return code if q and q["st"] != "draft" else None

    def menu(self, ctx) -> Reply:
        quizzes = self.upcoming()
        if len(quizzes) == 1 and not self.state.get("board"):
            return self.open(ctx, quizzes[0]["c"])
        rows = [[btn(("🔴 " if q["st"] == "live" else "🕒 ") + q["s"]["name"][:40], f"z:o:{q['c']}")]
                for q in quizzes]
        if self.state.get("board"):
            rows.append([btn("🏆 الترتيب العام", "z:bd")])
        text = "اختر الاختبار 👇" if quizzes else "لا يوجد اختبار قريب الآن. تابع القروب لمعرفة الموعد القادم."
        return Reply("🧠 الاختبارات\n\n" + text, kb(rows + [[btn("🏠 القائمة الرئيسية", "m")]]))

    def open(self, ctx, code: str) -> Reply:
        q = self.quizzes.get(code)
        home = [btn("🏠 القائمة الرئيسية", "m")]
        if not q or q["st"] == "draft":
            return Reply("❌ هذا الاختبار غير متاح.", kb([home]))
        s, m = q["s"], q["m"].get(str(ctx.chat_id))
        if q["st"] in ("check", "done"):
            lines = ["🏁 انتهى هذا الاختبار."]
            rows = []
            if m and any(a >= 0 for a in m["a"]):
                lines[0] = "🏁 لقد شاركت في هذا الاختبار وانتهى."
                if s["v_score"] in ("end", "close") or (s["v_score"] == "ok" and q["st"] == "done"):
                    lines.append(self.score_line(q, str(ctx.chat_id)))
                if q["st"] == "done" and s["v_ans"]:
                    rows.append([btn("📋 راجع إجاباتك", f"z:rv:{code}:0", BLUE)])
            return Reply("\n\n".join(lines), kb(rows + [home]))
        when = self.app.alarm._when(self.store.get_sub(ctx.chat_id), gmt(q["at"]))
        pace = {"sync": "السؤال يظهر للجميع معًا، وينتقل وحده بعد انتهاء وقته",
                "wait": "السؤال ينتقل وحده بعد انتهاء وقته",
                "fast": "السؤال ينتقل بعد إجابتك مباشرة"}[s["mode"]]
        join = "يمكنك الدخول حتى نهاية الاختبار" if not s["join"] else \
            f"يُغلق باب الدخول بعد {secs_label(s['join'] * 60)} من البدء"
        ice = (f"• 🧊 من يشارك هنا لا يشارك في اختبار آخر لمدة {self.admin.value(s, 'frz')}\n"
               if s.get("frz") else "")
        text = (f"🧠 {s['name']}\n\n📅 {date_label(gmt(q['at']))}، {when}\n"
                f"❓ {s['n']} سؤالًا، لكل سؤال {s['sec']} ثانية\n⌛ مدة الاختبار: {secs_label(duration(s))}\n\n"
                f"📌 القواعد:\n• {pace}\n• إجابتك الأولى نهائية\n• محاولة واحدة فقط\n• {join}\n{ice}\n")
        if q["st"] == "wait":
            if m:
                tail = ("✅ أنت مسجل. يصلك أول سؤال هنا تلقائيًا في الموعد." if s["mode"] == "sync"
                        else "✅ أنت مسجل. يصلك زر البدء في الموعد.")
                return Reply(text + tail, kb([[btn("✖️ إلغاء تسجيلي", f"z:un:{code}")], home]))
            return Reply(text + "سجّل الآن، وأذكّرك قبل الموعد 👇",
                         kb([[btn("🔔 سجّلني وذكّرني", f"z:j:{code}", GREEN)], home]))
        if m and m["f"]:
            score = "\n" + self.score_line(q, str(ctx.chat_id)) if s["v_score"] == "end" else ""
            return Reply("✅ لقد أنهيت هذا الاختبار، ولكل عضو محاولة واحدة." + score, kb([home]))
        if m and m["nx"]:
            return Reply("▶️ اختبارك جارٍ الآن في رسالة السؤال بالأعلى. الوقت لا يتوقف!",
                         kb([[btn("📍 أرسل السؤال هنا", f"z:j:{code}", GREEN)]]))
        return Reply(text + "🔴 الاختبار مفتوح الآن!", kb([[btn("▶️ ابدأ", f"z:j:{code}", GREEN)], home]))

    def frozen(self, uid: str, code: str, at: float) -> float:
        """موعد انتهاء تجميد العضو إذا كان مجمدًا في الوقت at، وإلا 0. من لم يجب عن شيء لا يُعد مشاركًا."""
        until = max((q["end"] + q["s"]["frz"] * 3600 for c, q in self.quizzes.items()
                     if c != code and q["s"].get("frz") and q["st"] in ("live", "check", "done")
                     and any(a >= 0 for a in q["m"].get(uid, {}).get("a", ()))), default=0)
        return until if until > at else 0

    @staticmethod
    def frozen_text(until: float) -> str:
        return ("🧊 شاركت في اختبار سابق، فلا يمكنك المشاركة في هذا الاختبار.\n"
                f"تستطيع المشاركة من جديد بعد: {when_label(until)}")

    def allowed(self, uid: int) -> bool | None:
        """هل هو عضو في أحد قروبات البوت؟ None إذا تعذّر التحقق."""
        sure = True
        for gid in self.store.groups():
            try:
                m = self.app.api.call("getChatMember", chat_id=gid, user_id=uid)
            except TelegramError as e:
                sure = sure and ("not found" in e.description.lower() or "participant" in
                                 e.description.lower())
                continue
            except OSError:
                sure = False
                continue
            if m["status"] in ("creator", "administrator", "member") or m.get("is_member"):
                return True
        return False if sure else None

    def join(self, ctx, code: str) -> Reply:
        """تسجيل قبل الموعد، أو بدء الاختبار وهو مفتوح."""
        q, uid, now = self.quizzes.get(code), str(ctx.chat_id), time.time()
        if not q or q["st"] not in ("wait", "live"):
            return self.open(ctx, code)
        s, sync = q["s"], q["s"]["mode"] == "sync"
        known = uid in q["m"]
        if not known and s["who"] == "group" and not ctx.is_admin:
            member = self.allowed(ctx.chat_id)
            if not member:
                return Reply(toast="هذا الاختبار لأعضاء القروب فقط. انضم للقروب ثم حاول من جديد."
                             if member is False else "تعذّر التحقق من عضويتك الآن. حاول بعد لحظات.",
                             alert=True)
        with self.store.lock:
            m = q["m"].get(uid)
            if q["st"] not in ("wait", "live"):
                return self.open(ctx, code)
            if m and m["f"]:
                return self.open(ctx, code)
            if m and m["nx"]:  # اختباره جارٍ: نعيد إرسال السؤال الحالي في الأسفل
                if m["i"] < 0 or (code, uid) in self._busy:
                    return Reply(toast="⏳ ثوانٍ ويصلك السؤال")
                left = round(m["nx"] - now)
                if left < 3:
                    return Reply(toast="⏳ السؤال التالي بعد ثوانٍ، اضغط مرة أخرى وقتها")
                old, m["mid"] = m["mid"], None
                text, markup = self.question(code, q, uid, m["i"], left)
                self._busy.add((code, uid))

                def again():
                    try:
                        self._deliver(uid, m, text, markup)
                        if old:
                            self.app.api.call("deleteMessage", chat_id=int(uid), message_id=old)
                    except (TelegramError, OSError):
                        pass  # حذفها العضو بنفسه
                    finally:
                        self._busy.discard((code, uid))
                self._submit(again)
                return Reply(toast="📍 هذا سؤالك الحالي")
            ice = self.frozen(uid, code, max(now, q["at"]))
            if ice and not ctx.is_admin and not (m and m.get("r")):
                return Reply(self.frozen_text(ice), kb([[btn("🏠 القائمة الرئيسية", "m")]]))
            live = q["st"] == "live"
            late = live and s["join"] and now > q["at"] + s["join"] * 60
            if late and not (m and m.get("r")):
                return Reply("🚪 أُغلق باب الدخول لهذا الاختبار.\nنراك في الاختبار القادم 🌟",
                             kb([[btn("🏠 القائمة الرئيسية", "m")]]))
            if not m:
                user = ctx.user
                name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
                m = q["m"][uid] = {"n": name or "عضو", "u": user.get("username") or "", "i": -1,
                                   "nx": 0, "at": 0, "a": [], "t": [], "mid": None, "f": 0}
                if ctx.is_admin:
                    m["ad"] = 1  # المشرف يجرّب ولا يدخل الترتيب
            if live:
                if sync:  # يبدأ من السؤال الحالي، وما فاته يُحسب بلا إجابة
                    k = max(0, int((now - q["at"]) // s["sec"]))
                    left = q["at"] + (k + 1) * s["sec"] - now
                    soon = now >= q["at"] and left >= 5
                    k -= soon or now < q["at"]  # أقل من 5 ثوانٍ: ننتظر السؤال التالي
                    if k + 1 >= s["n"]:
                        del q["m"][uid]
                        return Reply("🏁 الاختبار على وشك الانتهاء، فلا يمكن الدخول الآن.")
                    m.update(i=k, a=[-1] * (k + 1), t=[s["sec"] * 10] * (k + 1),
                             nx=now if soon else q["at"] + (k + 1) * s["sec"])
                    if soon:
                        m["cut"] = left
                else:
                    m["nx"] = now
            self.store.mark_dirty()
        if live:
            return Reply("🚀 انطلق! سؤالك يصلك الآن 👇")
        return self.open(ctx, code)

    def tell(self, q: dict, text: str):
        """رسالة لكل المسجلين (تغيّر الموعد أو أُلغي الاختبار)."""
        people = [int(u) for u in q["m"]]
        if people:
            self.app.run(lambda: send_many(self.app.api, people, lambda _: ("sendMessage", {"text": text})))

    def leave(self, ctx, code: str) -> Reply:
        with self.store.lock:
            q = self.quizzes.get(code)
            if q and q["st"] == "wait" and q["m"].pop(str(ctx.chat_id), None):
                self.store.mark_dirty()
        return self.open(ctx, code)

    def answer(self, ctx, code: str, i: int, pos: int) -> Reply:
        now, uid = time.time(), str(ctx.chat_id)
        with self.store.lock:
            q = self.quizzes.get(code)
            m = q and q["m"].get(uid)
            if not m or q["st"] != "live" or m["f"] or i != m["i"]:
                return Reply(toast="⌛ انتهى وقت هذا السؤال")
            if m["a"][i] != -1:
                return Reply(toast="إجابتك الأولى مسجلة ونهائية")
            if now > m["nx"] + GRACE:
                return Reply(toast="⌛ انتهى وقت هذا السؤال")
            m["a"][i] = options_of(q, uid, order_of(q, uid)[i])[pos]
            m["t"][i] = min(q["s"]["sec"] * 10, max(1, round((now - m["at"]) * 10)))
            fast = q["s"]["mode"] == "fast"
            if fast:
                m["nx"] = now
            self.store.mark_dirty()
            if not fast and self._waiting < WORKERS * 2 and (code, uid) not in self._busy:
                markup = self._keyboard(code, q, uid, i, pos)
                self._busy.add((code, uid))

                def mark():
                    try:
                        self.app.api.call("editMessageReplyMarkup", chat_id=ctx.chat_id,
                                          message_id=m["mid"], reply_markup=markup)
                    except (TelegramError, OSError):
                        pass
                    finally:
                        self._busy.discard((code, uid))
                self._submit(mark)
        return Reply(toast="✅ سُجلت إجابتك")

    def review(self, ctx, code: str, page: int, report: bool = False) -> Reply:
        """إجابات العضو مع الصحيح، بعد اعتماد النتائج فقط."""
        q, uid = self.get(code), str(ctx.chat_id)
        m = q["m"].get(uid)
        if q["st"] != "done" or not q["s"]["v_ans"] or not m or "res" in q:
            return Reply(toast="المراجعة غير متاحة لهذا الاختبار", alert=True)
        order = order_of(q, uid)
        pages = chunk(list(enumerate(order)), 10)
        lines = [f"📋 إجاباتك في «{q['s']['name']}»"]
        for k, qi in pages[page]:
            _, _, _, text, answers = q["qs"][qi]
            a = m["a"][k] if k < len(m["a"]) else -1
            icon = "🗑" if qi in q["bad"] else "✅" if a == 0 else "⌛" if a < 0 else "❌"
            lines.append(f"{k + 1}. {icon} {text}\nالصحيح: {answers[0]}"
                         + (f"\nإجابتك: {answers[a]}" if a > 0 else ""))
        nav = [btn("◀️ السابق", f"z:rv:{code}:{page - 1}")] if page else []
        if page < len(pages) - 1:
            nav.append(btn("▶️ التالي", f"z:rv:{code}:{page + 1}"))
        if report:
            lines.append("⚠️ اختر رقم السؤال الذي فيه خطأ 👇")
            rows = chunk([btn(str(k + 1), f"z:rq:{code}:{k}") for k, _ in pages[page]], 5)
            rows.append([btn("⬅️ رجوع", f"z:rv:{code}:{page}")])
        else:
            rows = [nav, [btn("⚠️ سؤال فيه خطأ؟", f"z:rp:{code}:{page}")]]
        return Reply("\n\n".join(lines), kb(rows))

    def report(self, ctx, code: str, k: int) -> Reply:
        q, uid = self.get(code), str(ctx.chat_id)
        m = q["m"][uid]
        if q["st"] != "done" or not q["s"]["v_ans"]:
            raise ValueError("not open")
        qi = order_of(q, uid)[k]
        with self.store.lock:
            if qi in m.setdefault("rp", []):
                return Reply(toast="وصل بلاغك عن هذا السؤال من قبل")
            m["rp"].append(qi)
            self.store.mark_dirty()
        _, _, _, text, answers = q["qs"][qi]
        self.app.groups.notify_admins(
            f"⚠️ بلاغ عن سؤال في «{q['s']['name']}»\nمن: {m['n']}\n\n{text}\nالصحيح عندنا: {answers[0]}\n"
            f"باقي الخيارات: {'، '.join(answers[1:])}",
            kb([[btn("🗑 إلغاء السؤال من الحسبة", f"qz:{code}:bad:{qi}", RED)]]))
        return Reply(toast="✅ وصل بلاغك للإدارة، شكرًا لك")

    def on_callback(self, ctx, parts: list[str]) -> Reply:
        act = parts[1] if len(parts) > 1 else ""
        if act == "a":
            return self.answer(ctx, parts[2], int(parts[3]), int(parts[4]))
        if act == "w":
            return Reply(toast="⏳ السؤال التالي يأتي وحده")
        if act == "":
            return self.menu(ctx)
        if act == "bd":
            if not self.state.get("board"):
                return Reply(toast="الترتيب العام غير متاح الآن")
            return Reply(self.admin.board_text("0", "9", 20, public=True),
                         kb([[btn("🏠 القائمة الرئيسية", "m")]]))
        code = parts[2]
        if act == "o":
            return self.open(ctx, code)
        if act == "j":
            return self.join(ctx, code)
        if act == "un":
            return self.leave(ctx, code)
        if act in ("rv", "rp"):
            return self.review(ctx, code, int(parts[3]), report=act == "rp")
        if act == "rq":
            return self.report(ctx, code, int(parts[3]))
        raise ValueError(act)
