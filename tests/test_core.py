"""اختبارات بدون إنترنت: python -m unittest discover tests"""

import copy
import gzip
import json
import random
import sys
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot.telegram  # noqa: E402
from bot.activity import parse_range  # noqa: E402
from bot.core import (App, handle_update, load_content, media_call, normalize,  # noqa: E402
                      search, tokens)
from bot.storage import FILE_NAME, Store  # noqa: E402
from bot.telegram import TelegramError  # noqa: E402

bot.telegram.SEND_DELAY = 0
UTC = timezone.utc
CONTENT = load_content()
ADMIN = 1000

FAQ_FIXTURE = [
    {"title": "الحساب", "questions": [
        {"q": "كيف أفتح حساب؟", "a": "جواب الحساب", "keywords": ["فتح حساب", "تسجيل", "حساب"]},
        {"q": "كيف أسحب أرباحي؟", "a": "جواب السحب", "keywords": ["سحب", "اسحب"]}]},
    {"title": "عام", "questions": [
        {"q": "ما هي أوقات العمل؟", "a": "جواب الأوقات", "keywords": ["اوقات", "دوام"]},
        {"q": "أين تقع الفروع؟", "a": "جواب الفروع", "keywords": ["موقع", "فرع"]}]},
]


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.fail = {}  # method -> function(params) قد ترفع خطأ
        self.chat = {}
        self.chats = {}  # chat_id -> getChat، وغيرها يرجع self.chat
        self.blob = b""
        self._id = 100

    def call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            self.fail[method](params)
        if method == "getChat":
            return self.chats.get(params["chat_id"], self.chat)
        if method == "getFile":
            return {"file_path": "docs/1.json"}
        if method == "createChatInviteLink":
            self._id += 1
            return {"invite_link": f"https://t.me/+L{self._id}"}
        if method == "getChatAdministrators":
            return [{"user": {"id": 900}}]
        if method == "getChatMember":
            return {"status": "administrator", "can_pin_messages": True,
                    "can_delete_messages": True}
        if method in ("deleteMessage", "pinChatMessage", "unpinChatMessage", "leaveChat"):
            return True
        self._id += 1
        return {"message_id": self._id}

    def call_files(self, method, files, **params):
        self.calls.append((method, params))
        self.uploaded = files
        return {"message_id": 555}

    def download(self, path):
        return self.blob

    def of(self, method):
        return [p for m, p in self.calls if m == method]

    def last(self, method):
        return self.of(method)[-1]


def make_app(content=None):
    store = Store()
    store.load()
    app = App(FakeAPI(), content or copy.deepcopy(CONTENT), store, [ADMIN], run=lambda f: f())
    app.me = {"id": 999, "username": "Wealth_Excel_bot"}
    app.groups.welcome.delay = 0  # الترحيب فورًا في الاختبارات
    return app


GROUP = -100500


def added_to_group(by, status="administrator", pin=True, delete=True):
    return {"update_id": 11, "my_chat_member": {
        "chat": {"id": GROUP, "type": "supergroup", "title": "قروب التداول"},
        "from": {"id": by, "first_name": "سامي", "username": "sami"},
        "new_chat_member": {"status": status, "can_pin_messages": pin,
                            "can_delete_messages": delete}}}


def msg(text=None, chat_type="private", uid=42, **extra):
    m = {"message_id": 5, "chat": {"id": uid, "type": chat_type},
         "from": {"id": uid, "first_name": "أحمد"}, **extra}
    if text is not None:
        m["text"] = text
    return {"update_id": 1, "message": m}


def cb(data, uid=42, text="قائمة"):
    return {"update_id": 2, "callback_query": {
        "id": "cb1", "data": data, "from": {"id": uid, "first_name": "أحمد"},
        "message": {"message_id": 7, "chat": {"id": uid, "type": "private"}, "text": text}}}


def buttons(markup):
    return [b for row in markup["inline_keyboard"] for b in row]


def shown(api):
    """آخر نص ظهر للمستخدم (تعديل أو رسالة جديدة)."""
    return [p for m, p in api.calls if m in ("editMessageText", "sendMessage")][-1]


class TestContent(unittest.TestCase):
    def test_loads_and_all_buttons_fit(self):
        app = make_app()
        for data in ["m", "e", "f", "r", "a", "a:on", "a:tz:0:1", "a:ld", "a:ps", "a:tz",
                     "a:ofp:1"] + [f"r:{i}" for i in range(len(CONTENT["report"]["types"]))]:
            handle_update(cb(data), app)
            for b in buttons(shown(app.api).get("reply_markup") or {"inline_keyboard": []}):
                self.assertLessEqual(len(b.get("callback_data", "").encode()), 64)

    def test_bad_alarm_time_rejected(self):
        c = copy.deepcopy(CONTENT)
        c["alarm"]["events"][0]["time_gmt"] = "25:00"
        with self.assertRaises(ValueError):
            make_app(c)


class TestArabicSearch(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize("أوقاتُ الدوام!؟"), "اوقات الدوام")
        self.assertEqual(tokens("ما هي أوقات الدوام"), {"اوقات", "دوام"})

    def top(self, text):
        res = search(FAQ_FIXTURE, text)
        return FAQ_FIXTURE[res[0][1]]["questions"][res[0][2]]["q"] if res else None

    def test_matches_various_wordings(self):
        self.assertEqual(self.top("متى الدوام عندكم؟"), "ما هي أوقات العمل؟")
        self.assertEqual(self.top("وين موقعكم"), "أين تقع الفروع؟")
        self.assertEqual(self.top("بدي اسحب الارباح"), "كيف أسحب أرباحي؟")
        self.assertEqual(search(FAQ_FIXTURE, "مرحبا كيف حالك"), [])


class TestMenus(unittest.TestCase):
    def test_start(self):
        app = make_app()
        handle_update(msg("/start"), app)
        sent = app.api.last("sendMessage")
        self.assertIn("أحمد", sent["text"])
        self.assertIn("ويلث إكسل", sent["text"])
        self.assertEqual([b["callback_data"] for b in buttons(sent["reply_markup"])],
                         ["a", "e", "f", "acc", "r", "inv"])
        self.assertIn("تفعيل", buttons(sent["reply_markup"])[0]["text"])
        self.assertNotIn("غير رسمي", sent["text"])

    def test_button_colours(self):
        app = make_app()
        handle_update(msg("/start"), app)
        colours = lambda: {b["callback_data"]: b.get("style") for b in
                           buttons(app.api.last("sendMessage")["reply_markup"])}
        self.assertEqual(colours(), {"a": "success", "e": None, "f": None, "acc": None,
                                     "r": "danger", "inv": "primary"})
        app.alarm._edit(42, on=True)  # المنبه مفعّل: لا داعي للون
        handle_update(msg("/start"), app)
        self.assertIsNone(colours()["a"])

    def test_accounts_page(self):
        app = make_app()
        handle_update(cb("acc"), app)
        edit = app.api.last("editMessageText")
        self.assertIn("هذه هي الحسابات الرسمية", edit["text"])
        urls = [b.get("url") for b in buttons(edit["reply_markup"])]
        self.assertIn("https://t.me/wealthexcel_global", urls)
        self.assertIn("https://t.me/Maestro199411", urls)

    def test_ignores_groups(self):
        app = make_app()
        handle_update(msg("/start", chat_type="group"), app)
        self.assertEqual(app.api.calls, [])

    def test_empty_sections_say_soon(self):
        c = copy.deepcopy(CONTENT)
        c["explanations"]["topics"] = []
        app = make_app(c)
        handle_update(cb("e"), app)
        self.assertIn("قريبًا", app.api.last("editMessageText")["text"])
        handle_update(cb("f"), app)
        self.assertIn("قريبًا", app.api.last("editMessageText")["text"])

    def test_faq_flow_and_free_text(self):
        c = copy.deepcopy(CONTENT)
        c["faq"]["categories"] = FAQ_FIXTURE
        app = make_app(c)
        handle_update(cb("c:0"), app)
        self.assertIn("الحساب", app.api.last("editMessageText")["text"])
        handle_update(cb("q:0:1"), app)
        self.assertIn("جواب السحب", app.api.last("editMessageText")["text"])
        handle_update(msg("وين الفرع"), app)
        self.assertIn("جواب الفروع", app.api.last("sendMessage")["text"])

    def test_intents_and_fallback(self):
        app = make_app()
        handle_update(msg("عندي مشكلة بالسحب"), app)
        self.assertIn("نوع المشكلة", app.api.last("sendMessage")["text"])
        handle_update(msg("متى موعد الصفقة"), app)
        self.assertIn("منبه الصفقات", app.api.last("sendMessage")["text"])
        handle_update(msg("سؤال غريب جدا"), app)
        self.assertIn("لم أجد", app.api.last("sendMessage")["text"])

    def test_stale_button_and_edit_errors(self):
        app = make_app()
        handle_update(cb("q:99:0"), app)
        self.assertIn("لم يعد متاحًا", app.api.last("editMessageText")["text"])

        def not_modified(p):
            raise TelegramError("editMessageText", "Bad Request: message is not modified")
        app.api.fail["editMessageText"] = not_modified
        handle_update(cb("m"), app)
        self.assertFalse(app.api.of("sendMessage"))

        def gone(p):
            raise TelegramError("editMessageText", "Bad Request: message to edit not found")
        app.api.fail["editMessageText"] = gone
        handle_update(cb("m"), app)
        self.assertTrue(app.api.of("sendMessage"))


class TestExplanations(unittest.TestCase):
    def setUp(self):
        c = copy.deepcopy(CONTENT)
        c["explanations"]["topics"] = [
            {"title": "نص فقط", "text": "الشرح"},
            {"title": "من القناة", "posts": ["https://t.me/c/123456/7"]},
            {"title": "عدة ملفات", "text": "شرح", "videos": ["BAACAgQ", "document:XYZ"],
             "buttons": [{"text": "يوتيوب", "url": "https://youtube.com/x"}]},
        ]
        self.app = make_app(c)

    def test_text_topic(self):
        handle_update(cb("e:0"), self.app)
        self.assertIn("الشرح", self.app.api.last("editMessageText")["text"])

    def test_channel_video_is_copied_with_buttons(self):
        handle_update(cb("e:1"), self.app)
        p = self.app.api.last("copyMessage")
        self.assertEqual((p["from_chat_id"], p["message_id"]), (-100123456, 7))
        self.assertNotIn("caption", p)  # يبقى وصف المنشور الأصلي
        self.assertIn("reply_markup", p)

    def test_many_files(self):
        handle_update(cb("e:2"), self.app)
        self.assertEqual(self.app.api.last("sendVideo")["video"], "BAACAgQ")
        doc = self.app.api.last("sendDocument")
        self.assertEqual(doc["document"], "XYZ")
        self.assertIn("youtube", json.dumps(doc["reply_markup"]))

    def test_failed_post_offers_channel_link(self):
        def not_found(p):
            raise TelegramError("copyMessage", "Bad Request: message to copy not found")
        self.app.api.fail["copyMessage"] = not_found
        handle_update(cb("e:1"), self.app)
        sent = self.app.api.last("sendMessage")
        self.assertIn("تعذّر", sent["text"])
        urls = [b.get("url") for b in buttons(sent["reply_markup"])]
        self.assertIn("https://t.me/c/123456/7", urls)
        self.assertIn("e", [b.get("callback_data") for b in buttons(sent["reply_markup"])])

    def test_media_call_public_link(self):
        self.assertEqual(media_call("t.me/mychannel/5"),
                         ("copyMessage", {"from_chat_id": "@mychannel", "message_id": 5}))


class TestReport(unittest.TestCase):
    def test_contact_button(self):
        c = copy.deepcopy(CONTENT)
        c["report"]["types"] = [{"title": "سحب", "contact": "@support_team"},
                                {"title": "أخرى", "contact": ""}]
        app = make_app(c)
        handle_update(cb("r:0"), app)
        urls = [b.get("url") for b in buttons(app.api.last("editMessageText")["reply_markup"])]
        self.assertIn("https://t.me/support_team", urls)
        handle_update(cb("r:1"), app)
        edit = app.api.last("editMessageText")
        self.assertIn("قريبًا", edit["text"])
        self.assertFalse([b for b in buttons(edit["reply_markup"]) if "url" in b])


class TestAlarmSettings(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.sub = lambda: self.app.store.get_sub(42)

    def test_activation_asks_country_first(self):
        handle_update(cb("a"), self.app)
        self.assertIn("a:on", json.dumps(self.app.api.last("editMessageText")))
        handle_update(cb("a:on"), self.app)
        self.assertIn("اختر بلدك", self.app.api.last("editMessageText")["text"])
        handle_update(cb("a:tz:0:1"), self.app)
        self.assertEqual((self.sub()["on"], self.sub()["tz"]), (True, "Asia/Riyadh"))
        self.assertIn("تفعيل", self.app.api.last("answerCallbackQuery")["text"])
        panel = self.app.api.last("editMessageText")["text"]
        self.assertIn("6:30 م – 8:30 م بتوقيتك", panel)  # 15:30 GMT = 6:30 م السعودية، لساعتين
        self.assertIn("9:30 م – 12:30 ص بتوقيتك", panel)  # الأرباح 3 ساعات
        handle_update(msg("/start"), self.app)
        self.assertIn("مفعّل", buttons(self.app.api.last("sendMessage")["reply_markup"])[0]["text"])

    def test_settings(self):
        handle_update(cb("a:tz:0:1"), self.app)
        handle_update(cb("a:ev:0"), self.app)
        self.assertEqual(self.sub()["ev"], ["profit"])
        handle_update(cb("a:ev:1"), self.app)  # آخر تنبيه لا يُلغى
        self.assertEqual(self.sub()["ev"], ["profit"])
        self.assertTrue(self.app.api.last("answerCallbackQuery")["show_alert"])
        handle_update(cb("a:ev:0"), self.app)
        self.assertEqual(self.sub()["ev"], ["trade", "profit"])
        handle_update(cb("a:ld:30"), self.app)
        self.assertEqual(self.sub()["lead"], 30)
        handle_update(cb("a:of:-300:0"), self.app)
        self.assertEqual(self.sub()["tz"], "-300")
        self.assertIn("10:30 ص – 12:30 م بتوقيتك", self.app.api.last("editMessageText")["text"])
        handle_update(cb("a:ps:1"), self.app)
        self.assertGreater(self.sub()["pause"], datetime.now(UTC).timestamp())
        self.assertIn("متوقف مؤقتًا", self.app.api.last("editMessageText")["text"])
        handle_update(cb("a:rs"), self.app)
        self.assertEqual(self.sub()["pause"], 0)
        handle_update(cb("a:off"), self.app)
        self.assertFalse(self.sub()["on"])

    def test_test_alert_and_ack(self):
        handle_update(cb("a:t"), self.app)
        sent = self.app.api.last("sendMessage")
        self.assertIn("تجريبي", sent["text"])
        self.assertIn("a:sz:0", json.dumps(sent["reply_markup"]))
        handle_update(cb("a:ok", text="🔔 حان الآن"), self.app)
        edit = self.app.api.last("editMessageText")
        self.assertIn("✅ تمّ", edit["text"])
        self.assertNotIn("reply_markup", edit)


class TestScheduler(unittest.TestCase):
    T0 = datetime(2026, 11, 24, 15, 30, tzinfo=UTC)  # يوم ثلاثاء

    def setUp(self):
        self.app = make_app()
        self.alarm = self.app.alarm
        self.app.store.set_sub(42, {"on": True, "ev": ["trade", "profit"], "lead": 10,
                                    "tz": "Asia/Riyadh", "pause": 0})

    def texts(self):
        return [(p["chat_id"], p["text"]) for p in self.app.api.of("sendMessage")]

    def test_pre_alert_then_main_without_duplicates(self):
        self.alarm.tick(self.T0 - timedelta(minutes=10))
        self.alarm.tick(self.T0 - timedelta(minutes=9, seconds=50))
        texts = self.texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("يبدأ بعد 10 دقائق", texts[0][1])
        self.assertIn("6:30 م – 8:30 م بتوقيتك", texts[0][1])

        self.alarm.tick(self.T0)
        self.alarm.tick(self.T0 + timedelta(seconds=20))
        self.assertEqual(len(self.texts()), 2)
        main = self.app.api.last("sendMessage")
        self.assertIn("موعد الصفقة متاح الآن", main["text"])
        self.assertIn("a:ok", json.dumps(main["reply_markup"]))

    def test_skips_paused_off_and_other_days(self):
        self.app.store.set_sub(43, {"on": False, "ev": ["trade"], "lead": 0, "tz": None})
        self.app.store.set_sub(44, {"on": True, "ev": ["trade"], "lead": 0, "tz": None,
                                    "pause": self.T0.timestamp() + 3600})
        self.app.store.set_sub(45, {"on": True, "ev": ["profit"], "lead": 0, "tz": None})
        self.alarm.tick(self.T0)
        self.assertEqual([cid for cid, _ in self.texts()], [42])

        app2 = make_app()
        app2.store.set_sub(42, {"on": True, "ev": ["trade"], "lead": 0, "tz": None})
        app2.alarm.days = {0, 1, 2, 3, 4}  # من الاثنين إلى الجمعة
        app2.alarm.tick(datetime(2026, 11, 28, 15, 30, tzinfo=UTC))  # سبت
        self.assertFalse(app2.api.of("sendMessage"))

    def test_late_server_still_alerts_while_window_open(self):
        self.alarm.tick(self.T0 + timedelta(minutes=11))
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("يُغلق بعد ساعة و49 دقيقة", self.texts()[0][1])

        app2 = make_app()
        app2.store.set_sub(42, {"on": True, "ev": ["trade"], "lead": 0, "tz": None})
        app2.alarm.tick(self.T0 + timedelta(minutes=120))  # أُغلق الموعد
        self.assertFalse(app2.api.of("sendMessage"))

    def test_closing_reminder_skips_who_pressed_done(self):
        self.app.store.set_sub(46, {"on": True, "ev": ["trade"], "lead": 0, "tz": None})
        handle_update(cb("a:ok:0:20261124", uid=46, text="🔔"), self.app)
        self.alarm.tick(self.T0 + timedelta(minutes=105))  # قبل الإغلاق بربع ساعة
        closing = [(c, x) for c, x in self.texts() if "تنبيه أخير" in x]
        self.assertEqual([c for c, _ in closing], [42])
        self.assertIn("يُغلق بعد 15 دقيقة", closing[0][1])
        self.assertIn("8:30 م", closing[0][1])

    def test_blocked_user_is_unsubscribed(self):
        def blocked(p):
            raise TelegramError("sendMessage", "Forbidden: bot was blocked by the user", 403)
        self.app.api.fail["sendMessage"] = blocked
        self.alarm.tick(self.T0)
        self.assertFalse(self.app.store.get_sub(42)["on"])

    def test_snooze(self):
        self.alarm._now = lambda: self.T0 + timedelta(minutes=10)
        handle_update(cb("a:sz:0", text="🔔 موعد الصفقة متاح الآن"), self.app)
        self.assertIn("سأذكّرك", self.app.api.last("editMessageText")["text"])
        self.alarm.tick(self.T0 + timedelta(minutes=16))
        self.assertIn("تذكير: 📈 موعد الصفقة", self.app.api.last("sendMessage")["text"])

    def test_snooze_refused_when_window_closing_or_closed(self):
        self.alarm._now = lambda: self.T0 + timedelta(minutes=117)
        handle_update(cb("a:sz:0"), self.app)
        self.assertIn("يُغلق قبل ذلك", self.app.api.last("answerCallbackQuery")["text"])
        self.alarm._now = lambda: self.T0 + timedelta(minutes=130)
        handle_update(cb("a:sz:0"), self.app)
        self.assertIn("انتهى وقت", self.app.api.last("answerCallbackQuery")["text"])


class TestStorage(unittest.TestCase):
    def test_saves_to_pinned_document_and_loads_back(self):
        api = FakeAPI()
        store = Store(api=api, chat_id=ADMIN)
        self.assertTrue(store.load())
        store.set_sub(42, {"on": True})
        store.flush()
        self.assertEqual(api.of("sendDocument")[0]["chat_id"], ADMIN)
        self.assertEqual(api.last("pinChatMessage")["message_id"], 555)
        store.set_sub(43, {"on": False})
        store.flush()
        self.assertTrue(api.of("editMessageMedia"))
        blob = api.uploaded["file"][1]

        api2 = FakeAPI()
        api2.chat = {"pinned_message": {"message_id": 555, "document": {
            "file_name": FILE_NAME, "file_id": "F1"}}}
        api2.blob = blob
        store2 = Store(api=api2, chat_id=ADMIN)
        store2.load()
        self.assertEqual(set(store2.subs()), {42, 43})

    def test_moves_to_channel_and_warns_when_file_is_missing(self):
        api, notes = FakeAPI(), []
        api.blob = json.dumps({"subs": {"42": {"on": True}}, "groups": {"-5": {"title": "g"}}}).encode()
        ours = {"pinned_message": {"message_id": 7, "document": {
            "file_name": FILE_NAME, "file_id": "F1"}}}
        api.chats = {ADMIN: ours}  # الملف في المكان القديم فقط

        def new():
            return Store(api=api, chat_id=-100, fallback_chat_id=ADMIN, on_missing=notes.append)
        store = new()
        store.load()
        store.flush()
        self.assertEqual((set(store.subs()), set(store.groups())), ({42}, {-5}))
        self.assertEqual(api.last("sendDocument")["chat_id"], -100)
        self.assertEqual(api.last("pinChatMessage")["chat_id"], -100)
        self.assertEqual(notes, [True])

        api.chats = {-100: ours, ADMIN: {}}  # بعد النقل: يُقرأ من القناة بدون تنبيه
        new().load()
        self.assertEqual(notes, [True])

        api.chats = {-100: {"pinned_message": {"message_id": 9, "text": "رسالة أخرى"}}}
        new().load()  # لا ملف في أي مكان: تنبيه بدل البدء فارغًا بصمت
        self.assertEqual(notes, [True, False])

    def test_alerts_when_saving_stops_and_when_it_recovers(self):
        api, notes = FakeAPI(), []
        store = Store(api=api, chat_id=-100, on_save=notes.append)
        store.load()
        store._pinned, ok = True, api.call_files

        def denied(method, files, **p):
            raise TelegramError(method, "not enough rights", 403)
        api.call_files = denied
        store.set_sub(1, {"on": True})
        self.assertFalse(store.flush())
        self.assertEqual(notes, [])  # عطل لحظي: لا إزعاج
        store._failing_since -= 121
        store.flush()
        store.flush()
        self.assertEqual(notes, [False])
        api.call_files = ok
        self.assertTrue(store.flush())
        self.assertEqual(notes, [False, True])

    def test_daily_backup_uses_seven_messages(self):
        api = FakeAPI()
        store = Store(api=api, chat_id=-100)
        store.backup(date(2026, 12, 28))  # قبل التحميل: لا شيء
        self.assertEqual(api.calls, [])
        store.load()
        store.set_sub(42, {"on": True})
        for i in range(8):
            store.backup(date(2026, 12, 28) + timedelta(days=i))
            store.backup(date(2026, 12, 28) + timedelta(days=i))  # مرة واحدة في اليوم
        self.assertEqual(len(api.of("sendDocument")), 7)
        self.assertEqual(len(api.of("editMessageMedia")), 1)
        self.assertFalse(api.of("pinChatMessage"))
        name, blob, _ = api.uploaded["file"]
        self.assertEqual(name, "wealth_bot_state_2027-01-04.json")

        app = make_app()  # النسخة الاحتياطية تُسترجع بإرسالها للبوت
        app.api.blob = blob
        app.store.api = app.api
        handle_update(msg(uid=ADMIN, document={"file_name": name, "file_id": "F"}), app)
        self.assertEqual(app.store.get_sub(42), {"on": True})

    def test_no_save_when_load_failed(self):
        api = FakeAPI()

        def down(p):
            raise OSError("network down")
        api.fail["getChat"] = down
        store = Store(api=api, chat_id=ADMIN)
        self.assertFalse(store.load())
        store.set_sub(42, {"on": True})
        store.flush()
        self.assertFalse(api.of("sendDocument"))  # لا نكتب فوق البيانات القديمة


class TestAdmin(unittest.TestCase):
    def setUp(self):
        self.app = make_app()

    def test_myid_for_everyone_stats_for_admin_only(self):
        handle_update(msg("/myid"), self.app)
        self.assertIn("42", self.app.api.last("sendMessage")["text"])
        handle_update(msg("/stats"), self.app)
        self.assertNotIn("إحصائيات", self.app.api.last("sendMessage")["text"])
        handle_update(msg("/stats", uid=ADMIN), self.app)
        self.assertIn("إحصائيات", self.app.api.last("sendMessage")["text"])

    def test_video_and_forwarded_post_give_ids(self):
        handle_update(msg(uid=ADMIN, video={"file_id": "VID123"}), self.app)
        self.assertEqual(self.app.api.last("sendMessage")["text"], "VID123")
        handle_update(msg(uid=ADMIN, forward_origin={
            "type": "channel", "message_id": 9, "chat": {"id": -100555, "title": "قناتي"}}),
            self.app)
        self.assertIn("https://t.me/c/555/9", self.app.api.last("sendMessage")["text"])
        handle_update(msg(video={"file_id": "X"}), self.app)  # غير المدير
        self.assertIn("النصية", self.app.api.last("sendMessage")["text"])

    def test_restore_adds_missing_only(self):
        store, api = self.app.store, self.app.api
        store.set_sub(42, {"on": False})
        api.blob = json.dumps({"subs": {"42": {"on": True}, "43": {"on": True}},
                               "groups": {"-5": {"title": "g"}}, "users": {"43": 1}}).encode()
        doc = {"file_name": FILE_NAME, "file_id": "F"}
        store.api = api
        handle_update(msg(document=doc), self.app)  # غير المدير لا يقدر
        self.assertIsNone(store.get_sub(43))
        handle_update(msg(uid=ADMIN, document=doc), self.app)
        self.assertEqual(store.get_sub(42), {"on": False})  # الموجود لم يتغير
        self.assertEqual(store.get_sub(43), {"on": True})
        self.assertIn("القروبات: 1", api.last("sendMessage")["text"])

        for bad in (b"not json", b"[]", b'{"subs": {"x": {}}}', b'{"groups": {"-9": 5}}'):
            api.blob = bad
            handle_update(msg(uid=ADMIN, document=doc), self.app)
            self.assertIn("لم أستطع", api.last("sendMessage")["text"])
        self.assertEqual(set(store.groups()), {-5})

    def test_broadcast(self):
        handle_update(msg("مرحبا"), self.app)  # مستخدم 42
        handle_update(msg("/broadcast", uid=ADMIN, reply_to_message={"message_id": 77}), self.app)
        self.assertIn("ad:bc:77:a", json.dumps(self.app.api.last("sendMessage")))
        handle_update(cb("ad:bc:77:a", uid=42), self.app)  # غير المدير لا يقدر
        self.assertFalse(self.app.api.of("copyMessage"))
        handle_update(cb("ad:bc:77:a", uid=ADMIN), self.app)
        targets = {p["chat_id"] for p in self.app.api.of("copyMessage")}
        self.assertEqual(targets, {42, ADMIN})
        self.assertIn("انتهى الإرسال", self.app.api.last("sendMessage")["text"])

    def test_channel_admin_notifies_admin_privately(self):
        handle_update({"update_id": 9, "my_chat_member": {
            "chat": {"id": -100777, "type": "channel", "title": "قناة", "username": "chan"},
            "new_chat_member": {"status": "administrator"}}}, self.app)
        sent = self.app.api.last("sendMessage")
        self.assertEqual(sent["chat_id"], ADMIN)  # لا شيء يُكتب في القناة نفسها
        self.assertIn("-100777", sent["text"])
        self.assertEqual(len(self.app.api.of("sendMessage")), 1)


class TestGroups(unittest.TestCase):
    T0 = datetime(2026, 11, 24, 15, 30, tzinfo=UTC)

    def setUp(self):
        self.app = make_app()
        self.api = self.app.api

    def group_msgs(self):
        return [p for p in self.api.of("sendMessage") if p["chat_id"] == GROUP]

    def test_only_admin_can_register_group(self):
        handle_update(added_to_group(by=42), self.app)
        self.assertEqual(self.api.last("leaveChat")["chat_id"], GROUP)
        self.assertIsNone(self.app.store.get_group(GROUP))
        self.assertIn("فخرجت منه", self.api.last("sendMessage")["text"])

        handle_update(added_to_group(by=ADMIN, status="member"), self.app)
        self.assertTrue(self.app.store.get_group(GROUP)["on"])
        note = self.api.last("sendMessage")
        self.assertEqual(note["chat_id"], ADMIN)
        self.assertIn("تم تسجيل القروب", note["text"])
        self.assertIn("اجعلني مشرفًا", note["text"])

    def test_daily_cycle_post_pin_cleanup_unpin(self):
        handle_update(added_to_group(by=ADMIN), self.app)
        self.app.alarm.tick(self.T0)
        opened = self.group_msgs()[-1]
        self.assertIn("بدأ موعد الصفقة الآن", opened["text"])
        self.assertIn("من 3:30 م حتى 5:30 م بتوقيت غرينتش", opened["text"])
        self.assertTrue(any(p in opened["text"] for p in
                            CONTENT["alarm"]["events"][0]["group_open"]))
        self.assertIn("start=alarm", json.dumps(opened["reply_markup"]))
        first_id = self.app.store.get_group(GROUP)["last"]
        self.assertEqual(self.api.last("pinChatMessage")["message_id"], first_id)
        self.assertTrue(self.api.last("pinChatMessage")["disable_notification"])

        self.app.alarm.tick(self.T0 + timedelta(minutes=105))  # قبل الإغلاق بربع ساعة
        closing = self.group_msgs()[-1]
        self.assertIn("تنبيه أخير", closing["text"])
        self.assertEqual(self.api.last("deleteMessage")["message_id"], first_id)

        closing_id = self.app.store.get_group(GROUP)["last"]
        pins = len(self.api.of("pinChatMessage"))
        self.app.alarm.tick(self.T0 + timedelta(minutes=120))  # أُغلق الموعد
        ended = self.group_msgs()[-1]
        self.assertIn("🔒 انتهى موعد الصفقة لليوم", ended["text"])
        self.assertIn("الموعد القادم: جمع الأرباح الساعة 6:30 م", ended["text"])
        self.assertTrue(any(p in ended["text"] for p in
                            CONTENT["alarm"]["events"][0]["group_end"]))
        self.assertEqual(self.api.last("deleteMessage")["message_id"], closing_id)
        self.assertEqual(len(self.api.of("pinChatMessage")), pins)  # رسالة الإغلاق بلا تثبيت
        n = len(self.group_msgs())
        self.app.alarm.tick(self.T0 + timedelta(minutes=121))
        self.assertEqual(len(self.group_msgs()), n)  # بدون تكرار

        end_id = self.app.store.get_group(GROUP)["last"]
        self.app.alarm.tick(self.T0 + timedelta(minutes=180))  # فتح جمع الأرباح
        self.assertIn("بدأ موعد جمع الأرباح", self.group_msgs()[-1]["text"])
        self.assertEqual(self.api.last("deleteMessage")["message_id"], end_id)
        self.app.alarm.tick(self.T0 + timedelta(minutes=345))  # التنبيه الأخير 9:15 م
        self.assertIn("الإغلاق الساعة 9:30 م", self.group_msgs()[-1]["text"])
        self.app.alarm.tick(self.T0 + timedelta(minutes=360))  # إغلاق الأرباح 9:30 م
        self.assertIn("نلقاكم بكرة الساعة 3:30 م", self.group_msgs()[-1]["text"])

    def test_missing_rights_warns_admin_once(self):
        handle_update(added_to_group(by=ADMIN), self.app)

        def no_pin(p):
            raise TelegramError("pinChatMessage", "Bad Request: not enough rights")
        self.api.fail["pinChatMessage"] = no_pin
        self.app.alarm.tick(self.T0)
        self.app.alarm.tick(self.T0 + timedelta(minutes=105))
        warns = [p for p in self.api.of("sendMessage")
                 if p["chat_id"] == ADMIN and "صلاحية تثبيت" in p["text"]]
        self.assertEqual(len(warns), 1)

    def test_kicked_bot_removes_group(self):
        handle_update(added_to_group(by=ADMIN), self.app)

        def kicked(p):
            if p["chat_id"] == GROUP:
                raise TelegramError("sendMessage", "Forbidden: bot was kicked", 403)
        self.api.fail["sendMessage"] = kicked
        self.app.alarm.tick(self.T0)
        self.assertIsNone(self.app.store.get_group(GROUP))

    def test_groups_admin_menu(self):
        handle_update(added_to_group(by=ADMIN), self.app)
        handle_update(msg("/groups", uid=ADMIN), self.app)
        self.assertIn("قروب التداول", self.api.last("sendMessage")["text"])
        handle_update(cb(f"gr:{GROUP}", uid=ADMIN), self.app)
        self.assertIn("📌 التثبيت: ✅", self.api.last("editMessageText")["text"])
        handle_update(cb(f"gr:{GROUP}:t", uid=ADMIN), self.app)
        self.assertFalse(self.app.store.get_group(GROUP)["on"])
        n = len(self.group_msgs())
        self.app.alarm.tick(self.T0)  # القروب متوقف
        self.assertEqual(len(self.group_msgs()), n)
        handle_update(cb(f"gr:{GROUP}:x", uid=ADMIN), self.app)
        self.assertIn("رسالة تجريبية", self.group_msgs()[-1]["text"])
        handle_update(cb(f"gr:{GROUP}:rmy", uid=ADMIN), self.app)
        self.assertIsNone(self.app.store.get_group(GROUP))
        handle_update(cb("gr", uid=42), self.app)  # غير المدير
        self.assertIn("لم يعد متاحًا", self.api.last("editMessageText")["text"])

    def test_broadcast_to_groups(self):
        handle_update(added_to_group(by=ADMIN), self.app)
        handle_update(msg("مرحبا"), self.app)
        handle_update(msg("/broadcast", uid=ADMIN, reply_to_message={"message_id": 77}), self.app)
        self.assertIn("ad:bc:77:g", json.dumps(self.api.last("sendMessage")))
        handle_update(cb("ad:bc:77:g", uid=ADMIN), self.app)
        self.assertEqual({p["chat_id"] for p in self.api.of("copyMessage")}, {GROUP})
        handle_update(cb("ad:bc:77:x", uid=ADMIN), self.app)
        self.assertEqual({p["chat_id"] for p in self.api.of("copyMessage")}, {GROUP, 42, ADMIN})


class TestWelcome(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.api = self.app.api
        handle_update(added_to_group(by=ADMIN), self.app)

    def joined(self, *users):
        return {"update_id": 20, "message": {
            "message_id": 300, "chat": {"id": GROUP, "type": "supergroup", "title": "قروب التداول"},
            "new_chat_members": [{"id": uid, "first_name": name, "is_bot": False}
                                 for uid, name in users]}}

    def welcomes(self):
        return [p for p in self.api.of("sendMessage")
                if p["chat_id"] == GROUP and p.get("parse_mode") == "HTML"]

    def test_welcome_with_mention_and_button(self):
        handle_update(self.joined((77, "خالد")), self.app)
        w = self.welcomes()[-1]
        self.assertIn('<a href="tg://user?id=77">خالد</a>', w["text"])
        self.assertIn("قروب التداول", w["text"])
        self.assertIn("start=welcome", json.dumps(w["reply_markup"]))
        self.assertIn("معلومات أكثر", json.dumps(w["reply_markup"], ensure_ascii=False))

    def test_many_join_together_one_message(self):
        handle_update(self.joined((1, "أحمد"), (2, "سارة"), (3, "خالد"), (4, "منى"), (5, "علي")),
                      self.app)
        self.assertEqual(len(self.welcomes()), 1)
        self.assertIn("و3 آخرين", self.welcomes()[0]["text"])

    def test_no_duplicate_from_chat_member_update(self):
        handle_update(self.joined((77, "خالد")), self.app)
        handle_update({"update_id": 21, "chat_member": {
            "chat": {"id": GROUP, "type": "supergroup", "title": "قروب التداول"},
            "old_chat_member": {"status": "left", "user": {"id": 77}},
            "new_chat_member": {"status": "member",
                                "user": {"id": 77, "first_name": "خالد", "is_bot": False}}}},
            self.app)
        self.assertEqual(len(self.welcomes()), 1)

    def test_chat_member_join_when_join_messages_hidden(self):
        handle_update({"update_id": 22, "chat_member": {
            "chat": {"id": GROUP, "type": "supergroup", "title": "قروب التداول"},
            "old_chat_member": {"status": "left", "user": {"id": 88}},
            "new_chat_member": {"status": "member",
                                "user": {"id": 88, "first_name": "منى", "is_bot": False}}}},
            self.app)
        self.assertIn("tg://user?id=88", self.welcomes()[-1]["text"])

    def test_new_welcome_deletes_previous_and_expires_after_5_minutes(self):
        handle_update(self.joined((77, "خالد")), self.app)
        first = self.app.store.get_group(GROUP)["welcome_msg"]["id"]
        handle_update(self.joined((78, "سارة")), self.app)
        self.assertEqual(self.api.last("deleteMessage")["message_id"], first)
        second = self.app.store.get_group(GROUP)["welcome_msg"]["id"]
        n = len(self.api.of("deleteMessage"))
        self.app.groups.welcome.tick(time.time() + 60)  # بعد دقيقة: يبقى
        self.assertEqual(len(self.api.of("deleteMessage")), n)
        self.app.groups.welcome.tick(time.time() + 301)  # بعد 5 دقائق: يُحذف
        self.assertEqual(self.api.last("deleteMessage")["message_id"], second)
        self.assertNotIn("welcome_msg", self.app.store.get_group(GROUP))

    def test_ignores_bots_unregistered_groups_and_disabled(self):
        handle_update({"update_id": 23, "message": {
            "message_id": 301, "chat": {"id": GROUP, "type": "supergroup"},
            "new_chat_members": [{"id": 5, "first_name": "Spam", "is_bot": True}]}}, self.app)
        self.assertEqual(self.welcomes(), [])
        other = self.joined((77, "خالد"))
        other["message"]["chat"]["id"] = -100999  # قروب غير مسجل
        handle_update(other, self.app)
        self.assertEqual(self.welcomes(), [])
        handle_update(cb(f"gr:{GROUP}:w", uid=ADMIN), self.app)  # إيقاف الترحيب
        self.assertFalse(self.app.store.get_group(GROUP)["welcome"])
        handle_update(self.joined((79, "علي")), self.app)
        self.assertEqual(self.welcomes(), [])


class TestActivity(unittest.TestCase):
    T0 = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)  # خارج المواعيد

    def setUp(self):
        self.app = make_app()
        self.act = self.app.activity
        self.n = 0

    def say(self, uid, text=None, at=None, **extra):
        self.n += 1
        m = {"message_id": self.n, "date": int((at or self.T0).timestamp()),
             "chat": {"id": GROUP, "type": "supergroup", "username": "wealthexcelworldcommunity"},
             "from": {"id": uid, "first_name": f"عضو{uid}", "username": f"u{uid}"}, **extra}
        if text is not None:
            m["text"] = text
        handle_update({"update_id": self.n, "message": m}, self.app)

    def fresh(self, words=4):
        """نص جديد لا يشبه أي نص سابق."""
        self.k = getattr(self, "k", 0) + 1
        code = "".join("ابتثجحخدذر"[int(d)] for d in str(self.k))
        return " ".join(code + c + "ك" for c in "سشصضطظعغفقلمن"[:words])

    def good(self, uid, count, day=0):
        for i in range(count):
            self.say(uid, self.fresh(), self.T0 + timedelta(days=day, minutes=3 * i))

    def points(self, days=1):
        d = self.T0.date()
        return {int(s["id"]): s["points"] for s in self.act.rank(d, d + timedelta(days=days - 1))[0]}

    def test_only_real_messages_count(self):
        m = lambda k: self.T0 + timedelta(minutes=k)
        self.say(1, "هلا والله")                       # كلمتان
        self.say(1, "😂 😂 😂 😂")
        self.say(1, sticker={})
        self.say(1, "صباح الخير يا جماعة", m(1))        # +1
        self.say(1, "كيف حالكم اليوم جميعا", m(3))      # قبل مرور 3 دقائق
        self.say(1, "صباح الخير يا جماعة", m(5))        # مكررة
        self.say(1, "منقول من قناة أخرى", m(9), forward_origin={"type": "channel"})
        self.say(1, new_chat_members=[{"id": 1}])       # رسالة نظام
        self.say(900, "كلام من مشرف مجهول", m(6), sender_chat={"id": GROUP})
        self.assertEqual(self.points(), {1: 1})
        self.assertEqual(self.app.store.data["activity"]["2026-12-28"]["1"][0], 7)

        other = {"message_id": 1, "date": 1, "chat": {"id": -7, "type": "supergroup", "username": "x"},
                 "from": {"id": 5}, "text": "هذا قروب آخر تماما"}
        handle_update({"update_id": 1, "message": other}, self.app)
        self.assertEqual(self.points(), {1: 1})

    def test_example_from_plan_steady_member_beats_spammer(self):
        self.good(1, 200)  # 200 رسالة في يوم واحد: الحد 20
        for day in range(7):
            self.good(2, 8, day)  # 7 × 8
        for day in range(4):
            self.say(2, photo=[{}], at=self.T0 + timedelta(days=day, hours=4))  # 4 م: وقت الصفقة
            self.say(2, photo=[{}], at=self.T0 + timedelta(days=day, hours=4))  # الثانية لا تزيد
        self.assertEqual(self.points(7), {1: 20, 2: 7 * 8 + 4 * 5})
        # أي مدة = مجموع أجزائها، مهما كان التقسيم
        d = [self.T0.date() + timedelta(days=i) for i in range(7)]
        total = lambda a, b: {s["id"]: s["points"] for s in self.act.rank(d[a], d[b])[0]}["2"]
        for cut in range(6):
            self.assertEqual(total(0, cut) + total(cut + 1, 6), total(0, 6))

    def test_photo_points_only_inside_appointments(self):
        self.say(1, photo=[{}])  # 12 ظهرًا
        self.assertEqual(self.points(), {})
        self.say(1, photo=[{}], at=self.T0 + timedelta(hours=4))   # الصفقة
        self.say(1, photo=[{}], at=self.T0 + timedelta(hours=7))   # الأرباح
        self.assertEqual(self.points(), {1: 10})

    def test_parse_range(self):
        today = date(2027, 1, 10)
        self.assertEqual(parse_range("1/1 7/1", today), (date(2027, 1, 1), date(2027, 1, 7)))
        self.assertEqual(parse_range("من ٢٨/١٢ الى ٣/١", today), (date(2026, 12, 28), date(2027, 1, 3)))
        self.assertEqual(parse_range("2027-01-07 2027-01-01", today), (date(2027, 1, 1), date(2027, 1, 7)))
        self.assertEqual(parse_range("5/1/2027", today), (date(2027, 1, 5),) * 2)
        for bad in ("", "امس", "31/2 5/3", "1/1 2/1 3/1", "1-2-3-4"):
            with self.assertRaises(ValueError):
                parse_range(bad, today)

    def test_admin_flow_custom_range_and_publish(self):
        api = self.app.api
        self.good(1, 6)
        self.good(900, 6)  # مشرف: خارج الترتيب
        self.app.store.data["members"]["1"]["n"] = "<b>أحمد"
        handle_update(msg("/top"), self.app)  # غير المدير
        self.assertNotIn("تفاعل", api.last("sendMessage")["text"])
        handle_update(cb("tp:all"), self.app)
        self.assertIn("لم يعد متاحًا", api.last("editMessageText")["text"])

        handle_update(msg("/top", uid=ADMIN), self.app)
        self.assertIn("tp:c", json.dumps(api.last("sendMessage")))
        handle_update(cb("tp:c", uid=ADMIN), self.app)
        handle_update(msg("كلام", uid=ADMIN), self.app)
        self.assertIn("لم أفهم", api.last("sendMessage")["text"])
        handle_update(msg("2026-12-28", uid=ADMIN), self.app)
        out = api.last("sendMessage")
        self.assertIn("6 نقاط", out["text"])
        self.assertNotIn("عضو900", out["text"])
        pub = next(b["callback_data"] for b in buttons(out["reply_markup"])
                   if b["callback_data"].startswith("tp:pub"))
        self.assertEqual(pub, "tp:pub:20261228:20261228:10")

        sent = len(api.of("sendMessage"))
        handle_update(cb(pub, uid=ADMIN), self.app)
        self.assertEqual(len(api.of("sendMessage")), sent)  # لا نشر قبل التأكيد
        handle_update(cb(pub.replace("pub", "go"), uid=ADMIN), self.app)
        posted = api.last("sendMessage")
        self.assertEqual(posted["chat_id"], "@WealthExcelWORLDCommunity")
        self.assertIn('<a href="tg://user?id=1">&lt;b&gt;أحمد</a>', posted["text"])

    def test_any_count_full_list_and_pages(self):
        api = self.app.api
        for uid in range(1, 46):                      # 45 بنقاط
            self.good(uid, 1 + uid % 3)
        self.say(77, "هلا")                           # شارك بلا نقاط
        span = "20261228:20261228"
        edit = lambda data: (handle_update(cb(data, uid=ADMIN), self.app),
                             api.last("editMessageText"))[1]
        labels = lambda m: [b["text"] for b in buttons(m["reply_markup"])]
        members = lambda m: m["text"].count("💬 الرسائل")

        view = edit(f"tp:v:{span}:10:0")
        self.assertEqual(members(view), 10)
        self.assertIn("✅ أول 10", labels(view))
        self.assertNotIn("▶️ التالي", labels(view))

        full = edit(f"tp:v:{span}:0:0")               # الكل: 46 في 3 صفحات
        self.assertIn("كل المشاركين (46)", full["text"])
        self.assertEqual(members(full), 20)
        self.assertIn("✅ 👥 الكل", labels(full))
        last = edit(f"tp:v:{span}:0:2")
        self.assertEqual(members(last), 6)
        self.assertIn("46. عضو77 (@u77): 0 نقطة", last["text"])
        self.assertNotIn("▶️ التالي", labels(last))
        self.assertEqual(members(edit(f"tp:v:{span}:0:99")), 6)  # صفحة لم تعد موجودة

        handle_update(cb(f"tp:n:{span}", uid=ADMIN), self.app)   # عدد يكتبه المدير
        for bad in ("كثير", "0", "-5"):
            handle_update(msg(bad, uid=ADMIN), self.app)
            self.assertIn("❌", api.last("sendMessage")["text"])
        handle_update(msg("٣٥", uid=ADMIN), self.app)
        out = api.last("sendMessage")
        self.assertIn("أفضل 35", out["text"])
        self.assertIn("صفحة 1 من 2", out["text"])
        self.assertIn("✅ أول 35", labels(out))
        self.assertIn("📣 نشر أول 35", labels(out))
        self.assertIn("📣 نشر أول 50", labels(full))             # الكل لا يُنشر كله

        n = len(api.of("sendMessage"))
        handle_update(cb(f"tp:go:{span}:35", uid=ADMIN), self.app)
        posted = api.of("sendMessage")[n:]
        self.assertEqual([members(p) for p in posted], [20, 15])
        for m in (view, full, last, out):
            for b in buttons(m["reply_markup"]):
                self.assertLessEqual(len(b["callback_data"].encode()), 64)

    def test_copy_paste_does_not_count(self):
        at = lambda day, n: self.T0 + timedelta(days=day, minutes=3 * n)
        article = ("ان النجاح في هذا المجال يحتاج الى صبر طويل ومتابعة يومية "
                   "وعدم التسرع في اتخاذ القرارات المهمة مهما كانت الظروف صعبة")
        self.say(1, article, at(0, 0))
        self.say(1, article + " 🔥🔥", at(0, 1))                      # إيموجي
        self.say(1, article.replace("طويل", "كبير"), at(0, 2))       # كلمة واحدة
        self.say(1, "يا شباب " + article, at(0, 3))                  # مقدمة
        self.say(1, article, at(3, 0))                               # بعد 3 أيام
        self.say(2, article, at(0, 5))                               # عضو آخر نسخها
        self.assertEqual(self.points(4), {1: 1})
        self.say(1, article, at(7, 0))                               # بعد أسبوع
        self.assertEqual(self.points(8), {1: 2})

        self.say(3, "صباح الخير يا جماعة", at(8, 0))                  # تحية قصيرة: لكل عضو
        self.say(4, "صباح الخير يا جماعة", at(8, 0))
        self.say(3, "كيف كانت صفقتكم اليوم يا شباب", at(8, 1))        # كلام مختلف
        self.assertEqual({k: v for k, v in self.points(9).items() if k > 2}, {3: 2, 4: 1})
        self.assertNotIn("النجاح", json.dumps(self.app.store.data, ensure_ascii=False))

    def test_different_texts_are_not_confused(self):
        words = "سوق ذهب صفقة ربح خسارة هدف خطة وقت شمعة اتجاه دعم مقاومة صبر قرار فرصة".split()
        texts = [" ".join(random.Random(i).sample(words, 9)) for i in range(200)]
        self.app.activity.cfg["message_cap"] = 999
        for i, t in enumerate(texts):
            self.say(1, t, self.T0 + timedelta(minutes=3 * i))
        self.assertGreater(self.points()[1], 190)

    def test_exclude_member_and_bring_back(self):
        api = self.app.api
        self.good(1, 5), self.good(2, 3)
        span = "20261228:20261228"
        send = lambda t: (handle_update(msg(t, uid=ADMIN), self.app), api.last("sendMessage"))[1]
        press = lambda d: handle_update(cb(d, uid=ADMIN), self.app)
        press(f"tp:x:{span}")
        self.assertIn("لم أجد", send("99")["text"])
        self.assertIn("عضو1", send("1")["text"])            # رقم الترتيب
        self.assertEqual(self.points(), {1: 5, 2: 3})       # لا شيء قبل التأكيد
        press("tp:ban:1")
        self.assertEqual(self.points(), {2: 3})
        press(f"tp:x:{span}")
        self.assertIn("عضو2", send("@U2")["text"])          # يوزر
        press("tp")
        self.assertIn("المستبعدون (1)", json.dumps(api.last("editMessageText"), ensure_ascii=False))
        handle_update(cb("tp:unban:1"), self.app)           # غير المدير
        self.assertEqual(self.points(), {2: 3})
        press("tp:unban:1")
        self.assertEqual(self.points(), {1: 5, 2: 3})

    def test_top20_fits_in_one_message_and_old_days_are_dropped(self):
        for uid in range(1, 30):
            self.say(uid, "رسالة طويلة فيها كلام")
            self.app.store.data["members"][str(uid)] = {"n": "ن" * 128, "u": "u" * 32}
        d = self.T0.date()
        for public in (False, True):
            text, = self.act._pages(d, d, 20, public)
            self.assertLess(len(text), 4096)
            self.assertIn("20.", text)
        self.good(1, 1, day=90)
        self.assertEqual(list(self.app.store.data["activity"]), ["2027-03-28"])

    def test_counter_is_saved_lazily_but_not_lost_on_shutdown(self):
        api = FakeAPI()
        store = self.app.store = Store(api=api, chat_id=1)
        store.load()
        store.flush()
        saved = len(api.calls)
        self.good(1, 3)
        store.flush()
        self.assertEqual(len(api.calls), saved)
        store.flush(final=True)
        blob = api.uploaded.get("document", api.uploaded.get("file"))[1]
        self.assertIn(b"2026-12-28", gzip.decompress(blob))


class TestLongMessages(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.api, self.long = self.app.api, self.app.groups.long
        handle_update(added_to_group(by=ADMIN), self.app)
        self.n = 0

    def press(self, data, uid=ADMIN):
        handle_update(cb(f"gr:{GROUP}:l{data}", uid=uid), self.app)

    def say(self, words, uid=1, key="message", **extra):
        self.n += 1
        m = {"message_id": self.n, "date": int(time.time()), "text": " ".join(["كلمة"] * words),
             "chat": {"id": GROUP, "type": "supergroup", "username": "WealthExcelWORLDCommunity"},
             "from": {"id": uid, "first_name": "<أحمد>"}, **extra}
        handle_update({"update_id": self.n, key: m}, self.app)

    def deleted(self):
        return [p["message_id"] for p in self.api.of("deleteMessage")]

    def notices(self):
        return [p["text"] for p in self.api.of("sendMessage") if p["chat_id"] == GROUP]

    def test_off_by_default_then_deletes_with_notice(self):
        self.say(500)
        self.assertEqual(self.deleted(), [])
        self.press(":on:1")
        self.say(50)                                    # على الحد تمامًا: مسموحة
        self.assertEqual(self.deleted(), [])
        self.say(51)
        self.assertEqual(self.deleted(), [3])
        self.assertIn("رسالتك طويلة", self.notices()[0])
        self.assertNotIn("50", self.notices()[0])  # الحد لا يُكشف للأعضاء
        self.assertIn("&lt;أحمد&gt;", self.notices()[0])
        self.long.tick(time.time() + 30)
        self.assertEqual(self.deleted(), [3])
        self.long.tick(time.time() + 61)                # التنبيه يُحذف بعد دقيقة
        self.assertEqual(len(self.deleted()), 2)
        self.press("")
        self.assertIn("مخالفات اليوم: 1", self.api.last("editMessageText")["text"])

    def test_edited_message_and_exemptions(self):
        self.press(":on:1")
        self.say(80, key="edited_message")
        self.assertEqual(self.deleted(), [1])
        before = self.deleted()
        self.say(80, uid=900)                                                # مشرف
        self.say(80, uid=ADMIN)                                              # مدير البوت
        self.say(80, sender_chat={"id": GROUP})                              # مشرف مجهول
        self.say(80, sender_chat={"id": -5}, is_automatic_forward=True)      # القناة المرتبطة
        self.say(3, text=None, photo=[{}])                                   # صورة بلا نص
        self.say(3, text=None, photo=[{}], caption="صفقة اليوم")             # صورة بنص قصير
        self.assertEqual(self.deleted(), before)
        self.say(80, sender_chat={"id": -6, "title": "قناة"})                # عضو باسم قناته
        self.assertEqual(len(self.deleted()), len(before) + 2)               # الرسالة والتنبيه السابق

    def test_long_caption_counts_as_long_message(self):
        self.press(":on:1")
        self.press(":act:silent")
        long = " ".join(["word"] * 80)
        self.say(0, text=None, photo=[{}], caption=long)
        self.say(0, text=None, video={}, caption=long)
        self.say(0, text=None, photo=[{}], caption=long, key="edited_message")
        self.assertEqual(self.deleted(), [1, 2, 3])
        row = next(iter(self.app.store.data["activity"].values()))["1"]
        self.assertEqual(row[1], 0)                     # لا نقطة للنص

    def test_never_deletes_when_admins_are_unknown(self):
        self.press(":on:1")

        def down(p):
            raise TelegramError("getChatAdministrators", "Internal error", 500)
        self.api.fail["getChatAdministrators"] = down
        self.say(80)
        self.assertEqual(self.deleted(), [])

    def test_count_only_and_silent(self):
        self.press(":on:1")
        self.press(":act:count")
        self.say(80)
        self.assertEqual((self.deleted(), self.notices()), ([], []))
        row = next(iter(self.app.store.data["activity"].values()))["1"]
        self.assertEqual(row[:2], [1, 0])               # رسالة ظاهرة بلا نقطة
        self.press(":act:silent")
        self.say(80)
        self.assertEqual((self.deleted(), self.notices()), ([2], []))

    def test_mute_after_three_needs_permission(self):
        self.press(":on:1")
        self.press(":mute:1")
        self.assertIn("حظر المستخدمين", self.api.last("answerCallbackQuery")["text"])
        self.assertFalse(self.long.settings(GROUP)["mute"])
        real = self.api.call
        self.api.call = lambda m, **p: {**real(m, **p), "can_restrict_members": True} \
            if m == "getChatMember" else real(m, **p)
        self.press(":mute:1")
        for _ in range(2):
            self.say(80)
        self.assertEqual(self.api.of("restrictChatMember"), [])
        self.say(80)
        muted = self.api.last("restrictChatMember")
        self.assertEqual((muted["user_id"], muted["permissions"]), (1, {"can_send_messages": False}))
        self.assertAlmostEqual(muted["until_date"], time.time() + 3600, delta=5)
        self.assertIn("بعد ساعة", self.notices()[-1])

    def test_custom_limit_and_admin_only(self):
        self.press(":ask")
        for bad in ("كثير", "2", "5000"):
            handle_update(msg(bad, uid=ADMIN), self.app)
            self.assertIn("❌", self.api.last("sendMessage")["text"])
        handle_update(msg("٤٠", uid=ADMIN), self.app)
        self.assertIn("الحد: 40 كلمة", self.api.last("sendMessage")["text"])
        self.press(":on:1", uid=42)
        self.assertFalse(self.long.settings(GROUP)["on"])
        handle_update(cb(f"gr:{GROUP}", uid=ADMIN), self.app)
        self.assertIn("📏 الرسائل الطويلة: ❌",
                      json.dumps(self.api.last("editMessageText"), ensure_ascii=False))


class TestTelegram(unittest.TestCase):
    def test_retries_only_when_never_connected(self):
        import errno
        import urllib.error
        from unittest import mock
        api = bot.telegram.TelegramAPI("1:x")
        for code, tries in ((errno.ENETUNREACH, 3), (errno.ETIMEDOUT, 1)):
            err = urllib.error.URLError(OSError(code, "x"))
            with mock.patch.object(api, "_post_once", side_effect=err) as once, \
                    mock.patch("time.sleep"), self.assertRaises(urllib.error.URLError):
                api.call("sendMessage")
            self.assertEqual(once.call_count, tries)


class TestServer(unittest.TestCase):
    def test_commands_menu_only_in_private(self):
        import os
        from unittest import mock
        from bot import server
        api = FakeAPI()
        real = api.call
        api.call = lambda m, **p: real(m, **p) | ({"username": "b"} if m == "getMe" else {})
        with mock.patch.object(server, "API", api), \
                mock.patch.dict(os.environ, {"PUBLIC_URL": "https://x"}):
            self.assertIn("✅", server.ensure_webhook())
        self.assertEqual([p["scope"] for p in api.of("setMyCommands")], [{"type": "all_private_chats"}])
        self.assertEqual(api.of("deleteMyCommands"), [{}])  # النطاق الافتراضي الذي يشمل القروبات


class TestInvites(unittest.TestCase):
    DAY = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.app = make_app()
        self.inv, self.api = self.app.invites, self.app.api
        self.links = {}

    def link(self, uid):
        handle_update(cb("inv", uid=uid), self.app)
        self.links[uid] = self.app.store.data["links"][str(uid)]
        return self.links[uid]

    def move(self, uid, joins=True, by=None, link=None, day=0, username="WealthExcelWORLDCommunity", **extra):
        user = {"id": uid, "first_name": f"عضو{uid}", "is_bot": extra.pop("bot", False)}
        out, into = {"status": "left", "user": user}, {"status": "member", "user": user}
        upd = {"chat": {"id": GROUP, "type": "supergroup", "username": username},
               "date": int((self.DAY + timedelta(days=day)).timestamp()),
               "from": {"id": by, "first_name": f"عضو{by}"} if by else user,
               "old_chat_member": out if joins else into, "new_chat_member": into if joins else out, **extra}
        if link:
            upd["invite_link"] = {"invite_link": link, "creator": {"id": 999, "is_bot": True}}
        handle_update({"update_id": 1, "chat_member": upd}, self.app)

    def pts(self, uid, day=0, days=1):
        d = self.DAY.date() + timedelta(days=day)
        ranked = self.app.activity.rank(d, d + timedelta(days=days - 1))[0]
        return next((s["points"] for s in ranked if s["id"] == str(uid)), 0)

    def test_link_and_direct_add_share_one_balance(self):
        link = self.link(1)
        self.assertEqual(self.link(1), link)  # ثابت
        self.assertEqual(len(self.api.of("createChatInviteLink")), 1)
        self.move(50, link=link)
        self.assertEqual(self.pts(1), 0.5)
        self.move(51, by=1)
        self.assertEqual(self.pts(1), 1)

    def test_what_does_not_count(self):
        link = self.link(1)
        self.move(1, link=link)                                # رابطه هو
        self.move(50)                                          # دخل بنفسه
        self.move(51, link="https://t.me/+other")              # رابط آخر
        self.move(52, by=1, bot=True)                          # بوت
        self.move(53, by=900, via_join_request=True)           # مشرف وافق على طلبه
        self.move(54, link=link, username="other_group")       # قروب آخر
        self.move(50, joins=False)
        self.move(50, link=link)                               # كان عضوًا
        self.move(55, joins=False)                             # عضو قديم من قبل التشغيل
        self.move(55, by=1)
        self.assertEqual(self.app.store.data["invites"], {})

    def test_leaving_drops_points_and_return_restores_first_inviter(self):
        a, b = self.link(1), self.link(2)
        for uid in range(50, 60):
            self.move(uid, link=a)
        self.assertEqual(self.pts(1), 5)
        self.move(50, joins=False, day=90)      # غادر بعد أشهر: تنقص من يوم دخوله
        self.move(51, joins=False, by=900, day=90)
        self.assertEqual(self.pts(1), 4)
        self.move(50, link=b, day=100)          # عاد برابط شخص آخر
        self.assertEqual((self.pts(1), self.pts(2, day=100)), (4.5, 0))

    def test_daily_cap_is_fair(self):
        link = self.link(1)
        for uid in range(50, 72):
            self.move(uid, link=link)           # 22 عضوًا
        self.assertEqual(self.pts(1), 10)
        self.move(50, joins=False)
        self.move(51, joins=False)
        self.assertEqual(self.pts(1), 10)       # بقي 20
        self.move(52, joins=False)
        self.assertEqual(self.pts(1), 9.5)
        for uid in range(80, 84):
            self.move(uid, link=link, day=1)    # السقف لكل يوم وحده
        self.assertEqual((self.pts(1, day=1), self.pts(1, days=2)), (2, 11.5))

    def test_merged_into_top_with_messages(self):
        for uid in (50, 51, 52):
            self.move(uid, by=1)
        self.move(60, by=900)                   # مشرف: خارج الترتيب
        for uid, text in ((1, "رسالة طويلة فيها كلام"), (2, "رسالة أخرى فيها كلام")):
            handle_update({"update_id": 1, "message": {
                "message_id": 1, "date": int(self.DAY.timestamp()), "text": text,
                "chat": {"id": GROUP, "type": "supergroup", "username": "WealthExcelWORLDCommunity"},
                "from": {"id": uid, "first_name": f"عضو{uid}"}}}, self.app)
        d = self.DAY.date()
        text, = self.app.activity._pages(d, d, 10)
        self.assertIn("🥇 عضو1: 2.5 نقطة\n💬 الرسائل 1 · 📸 الصور 0 · 👥 الدعوات المستقرة 3", text)
        self.assertNotIn("عضو900", text)
        self.assertIn("الرسائل 2 · المشاركون 2", text)

    def test_panel(self):
        self.link(1)
        now = int(datetime.now(UTC).timestamp())
        for uid in (50, 51, 52):
            self.move(uid, by=1, date=now)
        self.move(52, joins=False)
        handle_update(msg("/invite", uid=1), self.app)
        text = self.api.last("sendMessage")["text"]
        for part in (self.links[1], "المستقرون الآن: 2 · 🚪 غادروا: 1"):
            self.assertIn(part, text)
        self.assertNotIn("نقاط", text)  # النقاط للمدير فقط

        def denied(p):
            raise TelegramError("createChatInviteLink", "not enough rights", 400)
        self.api.fail["createChatInviteLink"] = denied
        handle_update(cb("inv", uid=3), self.app)
        self.assertIn("غير متاحة", self.api.last("editMessageText")["text"])
        self.assertIn("دعوة المستخدمين", self.api.last("sendMessage")["text"])  # تنبيه المدير

        def outsider(p):
            raise TelegramError("getChatMember", "member not found", 400)
        self.api.fail["getChatMember"] = outsider
        handle_update(cb("inv", uid=4), self.app)
        self.assertIn("لأعضاء القروب فقط", self.api.last("editMessageText")["text"])

    def test_daily_review_catches_missed_leaves_only(self):
        for uid in (50, 51, 52):
            self.move(uid, by=1)

        def status(p):
            if p["user_id"] == 50:
                raise TelegramError("getChatMember", "Bad Request: member not found", 400)
            if p["user_id"] == 51:
                raise TelegramError("getChatMember", "Bad Request: chat not found", 400)
        self.api.fail["getChatMember"] = status
        self.app.alarm.tick(self.DAY)                       # قبل 10 م: لا مراجعة
        self.assertEqual(self.pts(1), 1.5)
        self.app.alarm.tick(self.DAY.replace(hour=22, minute=5))
        self.assertEqual(self.pts(1), 1)                    # الخطأ العام لا يُسقط أحدًا
        n = len(self.api.of("getChatMember"))
        self.app.alarm.tick(self.DAY.replace(hour=22, minute=6))
        self.assertEqual(len(self.api.of("getChatMember")), n)


class TestPrivateMessages(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.api = self.app.api
        handle_update(msg("مرحبا"), self.app)  # المستخدم 42 (أحمد) بدأ البوت

    def test_user_saved_with_name(self):
        m = msg("hi")
        m["message"]["from"]["username"] = "ahmad_x"
        handle_update(m, self.app)
        self.assertEqual(self.app.store.get_user(42)["u"], "ahmad_x")
        self.assertEqual(self.app.store.find_users("AHMAD_X")[0][0], 42)
        self.assertEqual(self.app.store.find_users("أحمد")[0][0], 42)

    def test_send_flow_and_reply(self):
        handle_update(msg("/send 42", uid=ADMIN), self.app)
        self.assertIn("أرسل الآن الرسالة", self.api.last("sendMessage")["text"])
        handle_update(msg("مرحبا أحمد، كيف أقدر أساعدك؟", uid=ADMIN), self.app)
        self.assertIn("ad:sd:5:42", json.dumps(self.api.last("sendMessage")))
        handle_update(cb("ad:sd:5:42", uid=ADMIN), self.app)
        copied = self.api.last("copyMessage")
        self.assertEqual((copied["chat_id"], copied["from_chat_id"]), (42, ADMIN))
        self.assertIn('"rp"', json.dumps(copied["reply_markup"]))
        self.assertIn("تم إرسال", self.api.last("editMessageText")["text"])

        handle_update(cb("rp"), self.app)  # المستخدم يضغط «الرد على الإدارة»
        self.assertIn("اكتب ردك", self.api.last("sendMessage")["text"])
        handle_update(msg("شكرًا، عندي سؤال"), self.app)
        to_admin = [p for p in self.api.of("sendMessage") if p["chat_id"] == ADMIN][-1]
        self.assertIn("رد من أحمد", to_admin["text"])
        self.assertIn("ad:sn:42", json.dumps(to_admin["reply_markup"]))
        self.assertEqual(self.api.last("copyMessage")["chat_id"], ADMIN)
        self.assertIn("وصل ردك", self.api.last("sendMessage")["text"])
        handle_update(msg("سؤال عادي"), self.app)  # بعدها يرجع البوت لعمله العادي
        self.assertEqual(len([p for p in self.api.of("copyMessage") if p["chat_id"] == ADMIN]), 1)

    def test_cancel_and_unknown_user(self):
        handle_update(msg("/send @nobody", uid=ADMIN), self.app)
        self.assertIn("لم أجد", self.api.last("sendMessage")["text"])
        handle_update(msg("/send 42", uid=ADMIN), self.app)
        handle_update(msg("/cancel", uid=ADMIN), self.app)
        self.assertIn("تم الإلغاء", self.api.last("sendMessage")["text"])
        self.assertNotIn(ADMIN, self.app.pending)

    def test_user_search(self):
        handle_update(msg("/user أحمد", uid=ADMIN), self.app)
        self.assertIn("ad:us:42", json.dumps(self.api.last("sendMessage")))
        handle_update(cb("ad:us:42", uid=ADMIN), self.app)
        self.assertIn("🆔 42", self.api.last("editMessageText")["text"])
        handle_update(msg("/send 42", uid=42), self.app)  # غير المدير لا يملك الأمر
        self.assertNotIn(42, self.app.pending)


if __name__ == "__main__":
    unittest.main()
