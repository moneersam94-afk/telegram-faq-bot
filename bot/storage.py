"""حفظ بيانات البوت (مشتركو المنبه وإعداداتهم) بشكل دائم.

خوادم Render المجانية تمسح الملفات عند كل نشر أو إعادة تشغيل، لذلك تُحفظ البيانات
كملف JSON مثبّت في محادثة على تلجرام نفسه (قناة خاصة بالبوت وحده، أو محادثة المدير معه).
مكان الملف يُعرف من آخر رسالة مثبتة، لذلك يجب ألا يثبّت أحد رسالة أخرى هناك.
بدون محادثة تخزين تُحفظ في ملف محلي (مناسب للتجربة فقط).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from bot.telegram import TelegramError

FILE_NAME = "wealth_bot_state.json"
CAPTION = ("🗄 نسخة بيانات البوت (مشتركو المنبه وإعداداتهم).\n"
           "تتحدث تلقائيًا. لا تحذف هذه الرسالة ولا تلغِ تثبيتها.")
SECTIONS = ("subs", "users", "fired", "groups", "activity", "members")
# shortcut: عدّاد التفاعل يعيد رفع الملف كاملًا كل 5 دقائق، انقله لملف منفصل إذا تجاوز الملف 1MB
LAZY_SECONDS = 300


class Store:
    def __init__(self, api=None, chat_id=None, local_path=None, fallback_chat_id=None,
                 on_missing=None):
        self.api = api
        self.chat_id = chat_id
        self.fallback_chat_id = fallback_chat_id  # المكان القديم، يُقرأ إذا لم يوجد ملف في chat_id
        self.on_missing = on_missing  # on_missing(found_in_fallback): لم نجد الملف في مكانه
        self.local_path = Path(local_path) if local_path else None
        self.lock = threading.RLock()
        self._write_lock = threading.Lock()
        self.data = {k: {} for k in SECTIONS}
        self.ready = False  # لا نحفظ شيئًا قبل نجاح التحميل حتى لا نمسح البيانات القديمة
        self._dirty = False
        self._lazy_since = None  # تغيير غير عاجل ينتظر الحفظ منذ هذا الوقت
        self._msg_id = None
        self._pinned = False

    @property
    def remote(self) -> bool:
        return bool(self.api and self.chat_id)

    # ------------------------------------------------------------- load / save

    def load(self) -> bool:
        try:
            loaded = self._read() or {}
        except Exception as e:
            print("storage: load failed:", e, flush=True)
            return False
        self.merge(loaded)  # ما تغيّر قبل اكتمال التحميل له الأولوية
        self.ready = True
        if self.remote and not self._msg_id:
            self.mark_dirty()  # لننشئ الملف في مكانه الصحيح
            print(f"storage: file not pinned in {self.chat_id}, "
                  f"{'using the fallback copy' if loaded else 'starting EMPTY'}", flush=True)
            if self.on_missing:
                self.on_missing(bool(loaded))
        return True

    def merge(self, loaded: dict) -> dict[str, int]:
        """يضيف الناقص فقط ولا يمسّ الموجود. يرجع عدد ما أُضيف في كل قسم."""
        added = {}
        with self.lock:
            for k in SECTIONS:
                old = loaded.get(k) or {}
                added[k] = len(old.keys() - self.data[k].keys())
                self.data[k] = {**old, **self.data[k]}
        return added

    def read_file(self, file_id: str) -> dict:
        info = self.api.call("getFile", file_id=file_id)
        return json.loads(self.api.download(info["file_path"]).decode("utf-8"))

    def _read(self):
        if self.remote:
            for chat_id in (self.chat_id, self.fallback_chat_id):
                if not chat_id:
                    continue
                pinned = self.api.call("getChat", chat_id=chat_id).get("pinned_message") or {}
                doc = pinned.get("document") or {}
                if doc.get("file_name") == FILE_NAME:
                    data = self.read_file(doc["file_id"])
                    if chat_id == self.chat_id:
                        self._msg_id, self._pinned = pinned["message_id"], True
                    return data
            return None
        if self.local_path and self.local_path.exists():
            return json.loads(self.local_path.read_text(encoding="utf-8"))
        return None

    def mark_dirty(self):
        with self.lock:
            self._dirty = True

    def mark_lazy(self):
        """تغيير كثير التكرار (عدّاد الرسائل): يُحفظ خلال LAZY_SECONDS بدل 10 ثوانٍ."""
        with self.lock:
            self._lazy_since = self._lazy_since or time.time()

    def flush(self, final: bool = False) -> bool:
        with self._write_lock:
            with self.lock:
                lazy = self._lazy_since and (final or time.time() - self._lazy_since >= LAZY_SECONDS)
                if not self.ready or not (self._dirty or lazy):
                    return True
                payload = json.dumps(self.data, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")
                self._dirty, self._lazy_since = False, None
            try:
                self._write(payload)
                return True
            except Exception as e:
                self.mark_dirty()
                print("storage: save failed:", e, flush=True)
                return False

    def _write(self, payload: bytes):
        if self.remote:
            file = (FILE_NAME, payload, "application/json")
            if self._msg_id:
                try:
                    self.api.call_files(
                        "editMessageMedia", {"file": file}, chat_id=self.chat_id,
                        message_id=self._msg_id,
                        media={"type": "document", "media": "attach://file", "caption": CAPTION})
                    if not self._pinned:
                        self._pin()
                    return
                except TelegramError as e:
                    if "not modified" in e.description:
                        return
                    print("storage: edit failed, sending a new copy:", e, flush=True)
            msg = self.api.call_files("sendDocument", {"document": file}, chat_id=self.chat_id,
                                      caption=CAPTION, disable_notification=True)
            self._msg_id, self._pinned = msg["message_id"], False
            self._pin()
        elif self.local_path:
            tmp = self.local_path.with_suffix(".tmp")
            tmp.write_bytes(payload)
            tmp.replace(self.local_path)

    def _pin(self):
        self.api.call("pinChatMessage", chat_id=self.chat_id, message_id=self._msg_id,
                      disable_notification=True)
        self._pinned = True

    def run_saver(self, interval: int = 10):
        while True:
            time.sleep(interval if self.ready else 30)
            if not self.ready:
                self.load()
            else:
                self.flush()

    # ------------------------------------------------------------------ data

    def get_sub(self, chat_id) -> dict | None:
        with self.lock:
            sub = self.data["subs"].get(str(chat_id))
            return dict(sub) if sub else None

    def set_sub(self, chat_id, sub: dict):
        with self.lock:
            self.data["subs"][str(chat_id)] = dict(sub)
            self._dirty = True

    def subs(self) -> dict[int, dict]:
        with self.lock:
            return {int(k): dict(v) for k, v in self.data["subs"].items()}

    def touch_user(self, chat_id, user: dict | None = None):
        """يسجّل المستخدم (أول ظهور، واسمه ويوزره ليتمكن المدير من مراسلته)."""
        with self.lock:
            cur = self.data["users"].get(str(chat_id))
            info = dict(cur) if isinstance(cur, dict) else {
                "t": cur if isinstance(cur, int) else int(time.time())}  # الصيغة القديمة: رقم فقط
            if user:
                name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
                info.update(n=name, u=user.get("username") or "")
            if info != cur:
                self.data["users"][str(chat_id)] = info
                self._dirty = True

    def user_ids(self) -> list[int]:
        with self.lock:
            return [int(k) for k in self.data["users"]]

    def get_user(self, chat_id) -> dict | None:
        with self.lock:
            cur = self.data["users"].get(str(chat_id))
            if cur is None:
                return None
            return dict(cur) if isinstance(cur, dict) else {"t": cur}

    def find_users(self, query: str, limit: int = 10) -> list[tuple[int, dict]]:
        """بحث بالاسم أو اليوزر (بدون حساسية لحالة الأحرف)."""
        q = query.strip().lstrip("@").lower()
        exact, partial = [], []
        with self.lock:
            for k, v in self.data["users"].items():
                if not isinstance(v, dict):
                    continue
                user, name = (v.get("u") or "").lower(), (v.get("n") or "").lower()
                if q and q == user:
                    exact.append((int(k), dict(v)))
                elif q and (q in user or q in name):
                    partial.append((int(k), dict(v)))
        return (exact + partial)[:limit]

    # ---------------------------------------------------------------- groups

    def get_group(self, chat_id) -> dict | None:
        with self.lock:
            g = self.data["groups"].get(str(chat_id))
            return dict(g) if g else None

    def set_group(self, chat_id, group: dict):
        with self.lock:
            self.data["groups"][str(chat_id)] = dict(group)
            self._dirty = True

    def del_group(self, chat_id):
        with self.lock:
            if self.data["groups"].pop(str(chat_id), None) is not None:
                self._dirty = True

    def groups(self) -> dict[int, dict]:
        with self.lock:
            return {int(k): dict(v) for k, v in self.data["groups"].items()}

    def claim(self, key: str, ts: float) -> bool:
        """يعلّم مهمة (تنبيه معيّن) كمنفّذة. يرجع False إذا نُفذت من قبل."""
        with self.lock:
            if key in self.data["fired"]:
                return False
            self.data["fired"][key] = int(ts)
            self._dirty = True
            return True

    def has(self, key: str) -> bool:
        with self.lock:
            return key in self.data["fired"]

    def prune(self, before_ts: float):
        with self.lock:
            old = [k for k, t in self.data["fired"].items() if t < before_ts]
            for k in old:
                del self.data["fired"][k]
            if old:
                self._dirty = True
