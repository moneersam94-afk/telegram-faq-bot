"""دعوات القروب: رابط فريد لكل عضو، ونقاط للأعضاء الذين بقوا في القروب فقط.

    invites[المدعو] = [الداعي، يوم الدخول، 1 موجود / 0 غادر]   أول دعوة فقط، ولا تتغير أبدًا
    known[شخص] = 1   دخل بنفسه أو غادر القروب سابقًا، فلا يُحسب لأحد إذا عاد
    links[عضو] = رابطه الثابت
النقاط تُحسب عند الطلب من الموجودين الآن: لكل يوم دخول min(المستقرون × points، daily_cap).
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from datetime import date, datetime, timezone
from urllib.parse import quote

from bot import telegram
from bot.telegram import TelegramError
from bot.ui import Ctx, Reply, btn, home_row, kb, url_btn

UTC = timezone.utc
REVIEW_HOUR = 22  # غرينتش، بعد إغلاق آخر موعد
GONE = ("member not found", "user not found", "participant_id_invalid")


def is_in(member: dict | None) -> bool:
    status = (member or {}).get("status")
    return status in ("creator", "administrator", "member") or \
        (status == "restricted" and bool(member.get("is_member")))


def num(x: float) -> str:
    return f"{x:g}"


class Invites:
    def __init__(self, app):
        self.app = app
        self.cfg = app.content["invites"]
        self.group = app.content["activity"]["group"].lstrip("@")
        self._link_lock = threading.Lock()  # ضغطتان متتاليتان لا تنشئان رابطين

    # ------------------------------------------------------------ join / leave

    def on_chat_member(self, upd: dict):
        store, new = self.app.store, upd.get("new_chat_member") or {}
        user = new.get("user") or {}
        was, now = is_in(upd.get("old_chat_member")), is_in(new)
        if ((upd["chat"].get("username") or "").lower() != self.group.lower() or not store.ready
                or was == now or user.get("is_bot") or not user.get("id")):
            return
        uid = str(user["id"])
        with store.lock:
            invites, known = store.data["invites"], store.data["known"]
            if uid in invites:
                invites[uid][2] = int(now)  # العائد يرجع لداعيه الأول وبتاريخه الأصلي
            elif uid in known:
                return
            else:
                inviter = self._inviter(upd, uid) if now else None
                if inviter:
                    day = datetime.fromtimestamp(upd["date"], UTC).date().isoformat()
                    invites[uid] = [inviter, day, 1]
                else:
                    known[uid] = 1
            store.mark_dirty()

    def _inviter(self, upd: dict, uid: str) -> str | None:
        links, link = self.app.store.data["links"], upd.get("invite_link")
        if link:
            owner = next((u for u, url in links.items() if url == link.get("invite_link")), None)
            return owner if owner != uid else None
        actor = upd.get("from") or {}
        if (upd.get("via_join_request") or upd.get("via_chat_folder_invite_link")
                or actor.get("is_bot") or not actor.get("id") or str(actor["id"]) == uid):
            return None  # دخل بنفسه، أو وافق مشرف على طلبه
        self._remember(actor)
        return str(actor["id"])

    def _remember(self, user: dict):
        name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
        self.app.store.data["members"][str(user["id"])] = {"n": name, "u": user.get("username") or ""}

    # ----------------------------------------------------------------- points

    def stable(self, start: date | None = None, end: date | None = None) -> dict[str, Counter]:
        """{الداعي: {اليوم: عدد من دخلوا فيه وما زالوا موجودين}}"""
        out: dict[str, Counter] = {}
        with self.app.store.lock:
            for inviter, day, alive in self.app.store.data["invites"].values():
                if alive and (not start or start.isoformat() <= day <= end.isoformat()):
                    out.setdefault(inviter, Counter())[day] += 1
        return out

    def points(self, per_day: Counter) -> float:
        return sum(min(n * self.cfg["points"], self.cfg["daily_cap"]) for n in per_day.values())

    # ------------------------------------------------------------------- link

    def panel(self, ctx: Ctx) -> Reply:
        title, uid = self.cfg["title"], str(ctx.chat_id)
        group_btn = [url_btn("🌍 فتح القروب", f"https://t.me/{self.group}")]
        again = [btn("🔄 تحديث", "inv")]
        try:
            member = self.app.api.call("getChatMember", chat_id="@" + self.group,
                                       user_id=ctx.chat_id)
        except TelegramError:
            member = None
        if not is_in(member):
            return Reply(f"{title}\n\nالرابط لأعضاء القروب فقط. انضم للقروب أولًا ثم اضغط «تحديث».",
                         kb([group_btn, again, home_row()]))
        try:
            link = self._link(ctx.user)
        except TelegramError as e:
            print("invite link failed:", e, flush=True)
            self.app.groups.notify_admins(
                f"⚠️ لم أستطع إنشاء رابط دعوة في @{self.group}. أعطني صلاحية "
                f"«دعوة المستخدمين عبر الرابط».\n({e.description})")
            return Reply(f"{title}\n\n⏳ روابط الدعوة غير متاحة الآن، جرّب لاحقًا.",
                         kb([again, home_row()]))
        store, today = self.app.store, datetime.now(UTC).date().isoformat()
        mine = self.stable().get(uid, Counter())
        with store.lock:
            left = sum(1 for inviter, _, alive in store.data["invites"].values()
                       if inviter == uid and not alive)
        full = round(self.cfg["daily_cap"] / self.cfg["points"])
        text = (f"{title}\n\nهذا رابطك الخاص والثابت، شاركه مع أصدقائك:\n{link}\n\n"
                f"👥 المستقرون الآن: {sum(mine.values())} · 🚪 غادروا: {left}\n"
                f"📅 اليوم: {mine[today]} من {full}\n"
                f"⭐ نقاط الدعوات: {num(self.points(mine))}\n\n"
                f"كل عضوين جديدين = نقطة، حتى {num(self.cfg['daily_cap'])} نقاط في اليوم. "
                "النقطة تبقى ما دام العضو في القروب.")
        share = f"https://t.me/share/url?url={quote(link, safe='')}"
        return Reply(text, kb([[url_btn("📤 مشاركة الرابط", share)], again, home_row()]))

    def _link(self, user: dict) -> str:
        store, uid = self.app.store, str(user["id"])
        with self._link_lock:
            if uid not in store.data["links"]:
                # shortcut: إذا ألغى مشرف الرابط من إعدادات القروب لا نعرف، يُعالج إذا اشتكى أحد
                made = self.app.api.call("createChatInviteLink", chat_id="@" + self.group,
                                         name=f"{uid} {user.get('first_name') or ''}"[:32])
                with store.lock:
                    store.data["links"][uid] = made["invite_link"]
                    self._remember(user)
                    store.mark_dirty()
            return store.data["links"][uid]

    # ----------------------------------------------------------- daily review

    def tick(self, now: datetime):
        store = self.app.store
        if now.hour >= REVIEW_HOUR and store.data["invites"] and \
                store.claim(f"{now:%Y-%m-%d}|invites", now.timestamp()):
            self.app.run(self.review)

    def review(self):
        """احتياط إذا فات البوتَ خبر مغادرة: يسأل تلجرام عن كل مدعو موجود."""
        store = self.app.store
        with store.lock:
            alive = [uid for uid, inv in store.data["invites"].items() if inv[2]]
        gone = 0
        for uid in alive:
            try:
                out = not is_in(self.app.api.call("getChatMember", chat_id="@" + self.group,
                                                  user_id=int(uid)))
            except TelegramError as e:
                if e.retry_after:
                    time.sleep(e.retry_after + 1)
                out = any(g in e.description.lower() for g in GONE)  # أي خطأ آخر لا يُسقط أحدًا
            except OSError:
                out = False
            if out:
                gone += 1
                with store.lock:
                    store.data["invites"][uid][2] = 0
                    store.mark_dirty()
            time.sleep(telegram.SEND_DELAY)
        print(f"invites review: checked {len(alive)}, gone {gone}", flush=True)
