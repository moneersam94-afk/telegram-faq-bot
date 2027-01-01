"""مكتبة أسئلة الاختبارات: تُحفظ ملفًا في قناة التخزين الخاصة، وليس في الكود (المستودع عام).

الملف quiz_bank*.json يرسله المدير للبوت في الخاص: {"bank": [[المجال، المستوى، السؤال، [الصحيح، خطأ، خطأ، خطأ]]]}
رقم السؤال مشتق من نصه، فإعادة إرسال نفس الملف لا تكرر الأسئلة ولا تعيد المستخدم منها.
"""

from __future__ import annotations

import gzip
import json
import threading
import zlib

from bot.telegram import TelegramError

CATS = {"sci": "🔬 علوم", "spc": "🪐 فضاء", "med": "🩺 طب", "geo": "🌍 جغرافيا",
        "his": "🏛 تاريخ", "ara": "📖 لغة عربية", "isl": "🕌 إسلاميات", "spo": "⚽ رياضة",
        "tec": "💻 تقنية", "eco": "📈 اقتصاد وتداول", "log": "🧩 ذكاء ومنطق", "gen": "🎭 ثقافة عامة"}
LEVELS = {1: "سهل", 2: "متوسط", 3: "صعب"}
MIX = {1: 0.15, 3: 0.35}  # والباقي متوسط
MAX_Q, MAX_A = 250, 40


def question_id(text: str) -> int:
    return zlib.crc32(" ".join("".join(c if c.isalnum() else " " for c in text).split()).encode())


def check_question(row) -> list:
    """يرجع [المجال، المستوى، السؤال، الخيارات] أو يرفع ValueError."""
    cat, level, text, answers = row
    answers = [str(a).strip() for a in answers]
    text = str(text).strip()
    if (cat not in CATS or level not in LEVELS or not 0 < len(text) <= MAX_Q or len(answers) != 4
            or len(set(answers)) != 4 or not all(0 < len(a) <= MAX_A for a in answers)):
        raise ValueError(f"سؤال غير صالح: {text[:60]}")
    return [cat, level, text, answers]


class Bank:
    def __init__(self, app):
        self.app = app
        self.q: dict[int, list] = {}
        self._loaded = None  # file_id الذي حُمّل
        self._lock = threading.Lock()

    @property
    def state(self) -> dict:
        return self.app.store.data["quiz"]

    def load(self) -> bool:
        """يحمّل المكتبة عند أول حاجة إليها."""
        with self._lock:
            file_id = (self.state.get("lib") or {}).get("file")
            if not file_id:
                return bool(self.q)
            if self._loaded != file_id:
                try:
                    rows = self.app.store.read_file(file_id)["bank"]
                except (TelegramError, OSError, ValueError, KeyError, TypeError) as e:
                    print("quiz: bank not loaded:", type(e).__name__, e, flush=True)
                    return bool(self.q)
                self.q = {question_id(r[2]): r for r in rows}
                self._loaded = file_id
            return True

    def add_file(self, file_id: str) -> str:
        """المدير أرسل ملف أسئلة: يُضاف الجديد منه للمكتبة وتُحفظ في قناة التخزين."""
        store = self.app.store
        if not store.ready:
            return "⏳ لم أكمل تحميل البيانات بعد. أعد إرسال الملف بعد دقيقة."
        if self.state.get("lib") and not self.load():
            return "❌ لم أستطع قراءة المكتبة الحالية، فلم أغيّر شيئًا. حاول بعد دقيقة."
        try:
            rows = [check_question(r) for r in store.read_file(file_id)["bank"]]
        except (TelegramError, OSError, ValueError, KeyError, TypeError) as e:
            return f"❌ لم أستطع قراءة ملف الأسئلة، ولم يتغير شيء.\n{e}"
        new = {question_id(r[2]): r for r in rows}
        new = {i: r for i, r in new.items() if i not in self.q}
        if new:
            merged = {**self.q, **new}
            lib = {"file": file_id, "n": len(merged)}
            if store.remote:
                payload = json.dumps({"bank": list(merged.values())}, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")
                try:
                    sent = self.app.api.call_files(
                        "sendDocument",
                        {"document": ("quiz_bank.json", gzip.compress(payload), "application/json")},
                        chat_id=store.chat_id, disable_notification=True,
                        caption="📚 مكتبة أسئلة الاختبارات. لا تحذف هذه الرسالة.")
                    lib["file"] = sent["document"]["file_id"]
                except (TelegramError, OSError) as e:
                    return f"❌ لم أستطع حفظ المكتبة في قناة التخزين، ولم يتغير شيء.\n{e}"
            with self._lock, store.lock:
                self.q, self._loaded = merged, lib["file"]
                self.state["lib"] = lib
                store.mark_dirty()
        return (f"✅ أُضيف {len(new)} سؤالًا جديدًا، وتخطيت {len(rows) - len(new)} موجودة من قبل.\n"
                f"📚 المكتبة الآن: {len(self.q)} سؤالًا، المتاح منها {len(self.free())}.")

    def free(self, cats=(), level: int | None = None) -> list[int]:
        used = set(self.state.get("used") or [])
        return [i for i, r in self.q.items() if i not in used
                and (not cats or r[0] in cats) and (level is None or r[1] == level)]

    def pick(self, n: int, cats, level, rng, skip=()) -> list[int]:
        """n سؤالًا غير مستخدم: نسب الصعوبة أولًا، ثم توزيع متوازن على المجالات."""
        pool = [i for i in self.free(cats, level) if i not in skip]
        if len(pool) < n:
            raise ValueError(f"المتاح {len(pool)} سؤالًا فقط، والمطلوب {n}")
        rng.shuffle(pool)
        want = {k: round(n * part) for k, part in MIX.items()} if level is None else {}
        out, per_cat = [], dict.fromkeys(CATS, 0)

        def take(items, count):
            for _ in range(count):
                if not items:
                    return
                best = min(items, key=lambda i: per_cat[self.q[i][0]])
                items.remove(best)
                pool.remove(best)
                per_cat[self.q[best][0]] += 1
                out.append(best)

        for lvl, count in want.items():
            take([i for i in pool if self.q[i][1] == lvl], count)
        if level is None:
            take([i for i in pool if self.q[i][1] == 2], n - len(out))
        take(list(pool), n - len(out))  # مستوى لا يكفي: نكمل من الباقي
        return out

    def counts(self) -> dict:
        free = set(self.free())
        return {c: (sum(1 for i, r in self.q.items() if r[0] == c and i in free),
                    sum(1 for r in self.q.values() if r[0] == c)) for c in CATS}
