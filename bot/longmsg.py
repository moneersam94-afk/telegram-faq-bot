"""الرسائل الطويلة في القروبات: حد كلمات وإجراء لكل قروب، يضبطهما المدير من /groups.

إعدادات القروب: long = {on, limit, act: count|silent|warn, mute}
عدّاد اليوم:    long_day = [اليوم، عدد المخالفات، {العضو: مخالفاته}]
متوقف في كل قروب حتى يشغّله المدير. يشمل النص المرفق مع الصور والفيديو.
لا يمس المشرفين ولا منشورات القناة المرتبطة.
"""

from __future__ import annotations

import html
import time
from datetime import datetime, timezone

from bot.telegram import TelegramError
from bot.ui import GREEN, RED, Reply, btn, kb

LIMITS = (30, 50, 100)
ACTIONS = {"count": "لا تُحسب فقط", "silent": "حذف بصمت", "warn": "حذف مع تنبيه"}
DEFAULTS = {"on": False, "limit": 50, "act": "warn", "mute": False}
STRIKES = 3            # مخالفات في اليوم قبل الكتم
MUTE_SECONDS = 3600
NOTICE_SECONDS = 60    # عمر رسالة التنبيه في القروب
ADMINS_TTL = 600
LIMIT_HELP = "✏️ اكتب أقصى عدد كلمات مسموح، من 5 إلى 1000، مثل: 40\nللإلغاء: /cancel"


class LongMessages:
    def __init__(self, app):
        self.app = app
        self._admins: dict[int, tuple[float, set]] = {}
        # shortcut: في الذاكرة فقط، فتنبيه وقت إعادة التشغيل يبقى في القروب ويُحذف يدويًا
        self._notices: dict[int, tuple[float, int]] = {}

    def settings(self, cid: int) -> dict:
        return {**DEFAULTS, **((self.app.store.get_group(cid) or {}).get("long") or {})}

    # ---------------------------------------------------------------- check

    def check(self, msg: dict) -> bool:
        """True إذا كانت الرسالة طويلة وممنوعة في هذا القروب (فلا تُحسب)، وينفّذ الإجراء."""
        cid, text = msg["chat"]["id"], msg.get("text") or msg.get("caption") or ""
        s = self.settings(cid)
        if not s["on"] or len(text.split()) <= s["limit"]:
            return False
        user, sender = msg.get("from") or {}, msg.get("sender_chat")
        if sender:  # مشرف مجهول أو القناة المرتبطة. أما عضو يكتب باسم قناته فلا يُستثنى
            if sender["id"] == cid or msg.get("is_automatic_forward"):
                return False
        elif user.get("is_bot") or self._is_admin(cid, user.get("id")):
            return False
        strikes = self._count(cid, str((sender or user).get("id")))
        if s["act"] == "count":
            return True
        try:
            self.app.api.call("deleteMessage", chat_id=cid, message_id=msg["message_id"])
        except TelegramError as e:
            if "not found" not in e.description:
                self.app.groups._warn(cid, "لم أستطع حذف رسالة طويلة. أعطني صلاحية حذف الرسائل.")
                return True
        muted = s["mute"] and not sender and strikes >= STRIKES and self._mute(cid, user["id"])
        if s["act"] == "warn" or muted:
            self._notice(cid, user, sender, muted)
        return True

    def _is_admin(self, cid: int, uid) -> bool:
        at, ids = self._admins.get(cid, (0, set()))
        if time.time() - at > ADMINS_TTL:
            try:
                ids = {m["user"]["id"] for m in
                       self.app.api.call("getChatAdministrators", chat_id=cid)}
            except (TelegramError, OSError):
                return True  # لا نعرف المشرفين الآن: الأسلم ألا نحذف شيئًا
            self._admins[cid] = (time.time(), ids)
        return uid in ids or uid in self.app.admins

    def _today(self, cid: int) -> list:
        day = datetime.now(timezone.utc).date().isoformat()
        cur = (self.app.store.get_group(cid) or {}).get("long_day")
        return cur if cur and cur[0] == day else [day, 0, {}]

    def _count(self, cid: int, uid: str) -> int:
        store = self.app.store
        with store.lock:
            day, total, who = self._today(cid)
            who = {**who, uid: who.get(uid, 0) + 1}
            store.set_group(cid, {**store.get_group(cid), "long_day": [day, total + 1, who]})
            return who[uid]

    def _mute(self, cid: int, uid: int) -> bool:
        try:
            self.app.api.call("restrictChatMember", chat_id=cid, user_id=uid,
                              permissions={"can_send_messages": False},
                              until_date=int(time.time()) + MUTE_SECONDS)
        except TelegramError:
            self.app.groups._warn(cid, "لم أستطع كتم مخالف. أعطني صلاحية «حظر المستخدمين».")
            return False
        return True

    def _notice(self, cid: int, user: dict, sender: dict | None, muted: bool):
        # بدون ذكر الحد، حتى لا يكتب المخالف تحته بكلمة واحدة
        if sender:
            name = html.escape(sender.get("title") or "صديقنا", quote=False)
        else:
            name = (f'<a href="tg://user?id={user["id"]}">'
                    f'{html.escape(user.get("first_name") or "صديقنا", quote=False)}</a>')
        text = (f"🔇 يا {name}، تكررت رسائلك الطويلة اليوم، وستقدر تكتب بعد ساعة 🙏" if muted else
                f"📏 يا {name}، رسالتك طويلة، اختصرها وأرسلها من جديد 🙏")
        try:
            sent = self.app.api.call("sendMessage", chat_id=cid, text=text, parse_mode="HTML",
                                     disable_notification=True)
        except TelegramError as e:
            print(f"long message notice failed in {cid}: {e}", flush=True)
            return
        old = self._notices.get(cid)
        self._notices[cid] = (time.time(), sent["message_id"])
        if old:
            self._delete(cid, old[1])  # تنبيه واحد فقط في القروب

    def _delete(self, cid: int, message_id: int):
        try:
            self.app.api.call("deleteMessage", chat_id=cid, message_id=message_id)
        except (TelegramError, OSError):
            pass

    def tick(self, now_ts: float):
        for cid, (at, message_id) in list(self._notices.items()):
            if now_ts - at >= NOTICE_SECONDS:
                self._notices.pop(cid, None)
                self._delete(cid, message_id)

    # ------------------------------------------------------------- admin UI

    def panel(self, cid: int, toast: str | None = None) -> Reply:
        g, s = self.app.store.get_group(cid), self.settings(cid)
        base = f"gr:{cid}:l"

        def pick(label: str, chosen: bool, data: str) -> dict:
            return btn(("✅ " if chosen else "") + label, f"{base}:{data}")

        custom = s["limit"] not in LIMITS
        text = (f"📏 الرسائل الطويلة | {g.get('title', '')}\n\n"
                f"الحالة: {'🟢 مفعّل' if s['on'] else '⚪ متوقف'}\n"
                f"الحد: {s['limit']} كلمة\nالإجراء: {ACTIONS[s['act']]}\n"
                f"كتم من يكرر {STRIKES} مرات في اليوم: {'ساعة' if s['mute'] else 'لا'}\n"
                f"مخالفات اليوم: {self._today(cid)[1]}\n\n"
                "يشمل النص المرفق مع الصور والفيديو، ولا يشمل المشرفين.")
        rows = [[btn("⏸ إيقاف", f"{base}:on:0", RED) if s["on"]
                 else btn("▶️ تشغيل", f"{base}:on:1", GREEN)],
                [pick(f"{n} كلمة", s["limit"] == n, f"lim:{n}") for n in LIMITS],
                [pick(f"{s['limit']} كلمة" if custom else "✏️ عدد آخر", custom, "ask")],
                [pick(ACTIONS["count"], s["act"] == "count", "act:count"),
                 pick(ACTIONS["silent"], s["act"] == "silent", "act:silent")],
                [pick(ACTIONS["warn"], s["act"] == "warn", "act:warn")],
                [btn(f"🔇 كتم المتكرر: {'✅' if s['mute'] else '❌'}",
                     f"{base}:mute:{int(not s['mute'])}")],
                [btn("⬅️ رجوع", f"gr:{cid}")]]
        return Reply(text, kb(rows), toast)

    def _save(self, cid: int, **changes) -> Reply:
        store = self.app.store
        with store.lock:
            store.set_group(cid, {**store.get_group(cid), "long": {**self.settings(cid), **changes}})
        return self.panel(cid, toast="✅ تم الحفظ")

    def on_callback(self, ctx, cid: int, parts: list[str]) -> Reply:
        if not parts:
            return self.panel(cid)
        what, value = parts[0], parts[1] if len(parts) > 1 else ""
        if what == "on":
            return self._save(cid, on=value == "1")
        if what == "lim":
            return self._save(cid, limit=int(value))
        if what == "act" and value in ACTIONS:
            return self._save(cid, act=value)
        if what == "ask":
            ctx.app.pending[ctx.chat_id] = {"act": "long", "cid": cid}
            ctx.send(LIMIT_HELP)
            return Reply(toast="✏️ اكتب العدد")
        if what == "mute":
            if value == "1" and not self._can_restrict(cid):
                return Reply(toast="أعطني أولًا صلاحية «حظر المستخدمين» في هذا القروب.", alert=True)
            return self._save(cid, mute=value == "1")
        raise ValueError(what)

    def _can_restrict(self, cid: int) -> bool:
        try:
            me = self.app.api.call("getChatMember", chat_id=cid, user_id=self.app.me.get("id"))
        except TelegramError:
            return False
        return bool(me.get("can_restrict_members"))

    def on_limit(self, ctx, text: str, cid: int):
        """المدير كتب حدًا مخصصًا."""
        limit = int(text) if text.isdecimal() else 0
        if not 5 <= limit <= 1000:
            ctx.app.pending[ctx.chat_id] = {"act": "long", "cid": cid}
            ctx.send("❌ " + LIMIT_HELP)
            return
        if self.app.store.get_group(cid):
            reply = self._save(cid, limit=limit)
            ctx.send(reply.text, reply.markup)
