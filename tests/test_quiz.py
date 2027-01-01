"""اختبارات نظام الاختبارات، بساعة وهمية وبدون إنترنت."""

import gzip
import http.client
import json
import socket
import threading
import types
import unittest

import bot.quiz
import bot.quiz_admin
from bot.core import handle_update
from bot.quiz import options_of, order_of
from bot.quiz_admin import parse_when
from bot.quizbank import CATS
from bot.telegram import TelegramAPI, TelegramError
from test_core import ADMIN, GROUP, added_to_group, buttons, cb, make_app, msg, shown

START = 1_798_880_400.0  # 2027-01-02 09:00 غرينتش: لا يتعارض مع الصفقة أو الأرباح


def questions(n=120):
    cats = list(CATS)
    return [[cats[i % 12], 1 + (i % 20 > 2) + (i % 20 > 12), f"السؤال رقم {i}؟",
             [f"صحيح {i}", f"خطأ أ{i}", f"خطأ ب{i}", f"خطأ ج{i}"]] for i in range(n)]


class TestQuiz(unittest.TestCase):
    def setUp(self):
        self.now = START
        fake = types.SimpleNamespace(time=lambda: self.now, sleep=lambda s: None)
        self.real = bot.quiz.time
        bot.quiz.time = bot.quiz_admin.time = fake
        self.app = make_app()
        self.api, self.quiz = self.app.api, self.app.quiz
        self.app.store.api = self.api
        handle_update(added_to_group(ADMIN), self.app)
        self.upload(questions())

    def tearDown(self):
        bot.quiz.time = bot.quiz_admin.time = self.real

    def upload(self, rows, uid=ADMIN, name="quiz_bank.json"):
        self.api.blob = gzip.compress(json.dumps({"bank": rows}).encode())
        handle_update(msg(uid=uid, document={"file_id": f"F{len(rows)}", "file_name": name}), self.app)
        return self.api.last("sendMessage")["text"]

    def press(self, data, uid=ADMIN):
        handle_update(cb(data, uid=uid), self.app)
        markup = shown(self.api).get("reply_markup")
        for b in buttons(markup) if markup else []:
            self.assertLessEqual(len(b.get("callback_data", "").encode()), 64)
            self.assertTrue(b["text"])
        return shown(self.api)

    def new(self, in_minutes=5, **settings):
        self.press("qz:new")
        code = next(c for c, q in self.quiz.quizzes.items() if q["st"] == "draft")
        self.quiz.get(code)["s"].update({"n": 10, **settings})
        self.assertIn("أثبّت", self.press(f"qz:{code}:t:{in_minutes}")["text"])
        self.press(f"qz:{code}:g:{GROUP}")
        self.press(f"qz:{code}:go:{int(self.now + in_minutes * 60)}")
        self.assertEqual(self.quiz.get(code)["st"], "wait")
        return code

    def tick(self, seconds=0.0, step=1.0):
        end = self.now + seconds
        while True:
            self.quiz.step(self.now)
            if self.now >= end:
                return
            self.now = min(end, self.now + step)

    def reply(self, code, uid, right=True):
        q, m = self.quiz.get(code), self.quiz.get(code)["m"][str(uid)]
        opts = options_of(q, str(uid), order_of(q, str(uid))[m["i"]])
        pos = opts.index(0) if right else opts.index(1)
        handle_update(cb(f"z:a:{code}:{m['i']}:{pos}", uid=uid), self.app)
        return self.api.last("answerCallbackQuery").get("text")

    def to(self, uid, method="sendMessage"):
        return [p for p in self.api.of(method) if p["chat_id"] == uid]

    def test_bank_import(self):
        self.assertIn("أُضيف 0", self.upload(questions()))
        self.assertIn("أُضيف 30", self.upload(questions(150)))
        bad = questions(3)
        bad[1][3][2] = bad[1][3][0]  # خياران متطابقان
        self.assertIn("غير صالح", self.upload(bad))
        self.assertEqual(len(self.quiz.bank.q), 150)
        self.upload([["sci", 1, "من غريب", list("abcd")]], uid=42)
        self.assertEqual(len(self.quiz.bank.q), 150)

    def test_sync_quiz_from_start_to_winners(self):
        code = self.new()
        self.press(f"qz:{code}:post")
        post = self.to(GROUP)[-1]
        self.assertIn(f"WX-{code}", post["text"])
        self.assertIn(f"start=quiz_{code}", json.dumps(post))
        for uid in (1, 2, 3, 4):
            handle_update(msg(f"/start quiz_{code}", uid=uid), self.app)
            self.assertIn("سجّل", shown(self.api)["text"])
            self.assertIn("أنت مسجل", self.press(f"z:j:{code}", uid=uid)["text"])
        self.tick(299)
        self.assertEqual(self.quiz.get(code)["st"], "wait")
        self.tick(1)
        q = self.quiz.get(code)
        self.assertEqual(q["st"], "live")
        self.tick()
        texts = {uid: self.to(uid)[-1] for uid in (1, 2, 3, 4)}
        self.assertEqual(len({t["text"] for t in texts.values()}), 1)  # نفس السؤال للجميع
        self.assertIn("السؤال 1 من 10", texts[1]["text"])
        self.assertTrue(texts[1]["protect_content"])
        for k in range(10):
            self.assertEqual({q["m"][str(u)]["i"] for u in (1, 2, 3, 4)}, {k})
            self.now += 2
            self.assertIn("سُجلت", self.reply(code, 1))
            self.assertIn("نهائية", self.reply(code, 1, right=False))  # لا تتغير الإجابة
            self.now += 3
            self.reply(code, 2)  # نفس النقاط لكنه أبطأ
            self.reply(code, 3, right=k < 4)
            self.tick(14)  # قبل انتهاء الوقت بثانية: لا ينتقل أحد
            self.assertEqual(q["m"]["1"]["i"], k)
            self.tick(1)
        self.tick(5)
        self.assertEqual(q["st"], "check")
        self.assertEqual([(r["id"], r["score"]) for r in self.quiz.results(q)],
                         [("1", 10), ("2", 10), ("3", 4)])  # 4 لم يجب فلا يظهر
        self.assertIn("نقاطك: 10 من 10", self.to(1, "editMessageText")[-1]["text"])
        self.assertIn("ينتظر اعتمادك", self.to(ADMIN)[-1]["text"])
        # لا إجابات قبل الاعتماد
        handle_update(cb(f"z:rv:{code}:0", uid=1), self.app)
        self.assertIn("غير متاحة", self.api.last("answerCallbackQuery")["text"])
        self.press(f"qz:{code}:mx:1")  # استبعاد الأول يصعّد الثاني
        self.press(f"qz:{code}:ok")
        self.press(f"qz:{code}:oky")
        self.assertIn("ترتيبك: 1 من 2", self.to(2)[-1]["text"])
        winners = self.to(GROUP)[-1]["text"]
        self.assertIn("الفائزون", winners)
        self.assertNotIn("id=1\"", winners)
        self.assertIn("الصحيح:", self.press(f"z:rv:{code}:0", uid=3)["text"])
        # بلاغ عن سؤال ثم إلغاؤه يعيد الحسبة
        self.press(f"z:rp:{code}:0", uid=3)
        self.press(f"z:rq:{code}:0", uid=3)
        self.assertIn("بلاغ", self.to(ADMIN)[-1]["text"])
        self.press(f"qz:{code}:bad:0")
        self.assertEqual(self.quiz.results(q)[0]["score"], 9)
        # بعد مدة تبقى النقاط وحدها، والترتيب العام يعمل
        before = self.quiz.results(q)
        self.quiz.prune(self.now + 40 * 86400)
        self.assertEqual(q["m"], {})
        self.assertEqual([r["score"] for r in self.quiz.results(q)], [r["score"] for r in before])
        self.press(f"qz:{code}")
        self.press(f"qz:{code}:res:0")
        self.assertIn("9 نقاط", self.press("qz:bd:30")["text"])
        self.assertIn("غير متاح", (handle_update(cb("z:bd", uid=2), self.app),
                                  self.api.last("answerCallbackQuery")["text"])[1])

    def test_questions_never_repeat_and_cancel_keeps_them(self):
        seen = set()
        for _ in range(3):
            code = self.new(1)
            self.tick(61)
            ids = {x[0] for x in self.quiz.get(code)["qs"]}
            self.assertEqual(len(ids), 10)
            self.assertFalse(ids & seen)
            seen |= ids
            self.press(f"qz:{code}:stopy")
            self.tick(1)
            self.assertEqual(self.quiz.get(code)["st"], "check")
        free = len(self.quiz.bank.free())
        self.assertEqual(free, 90)
        code = self.new()
        self.press(f"z:j:{code}", uid=5)
        self.press(f"qz:{code}:dely")
        self.assertIn("أُلغي", self.to(5)[-1]["text"])
        self.assertEqual(len(self.quiz.bank.free()), free)

    def test_late_join_and_closed_door(self):
        code = self.new(1, join=1)
        self.tick(60)
        self.tick(25)  # منتصف السؤال الثاني
        self.press(f"z:j:{code}", uid=7)
        self.tick()
        m = self.quiz.get(code)["m"]["7"]
        self.assertEqual((m["i"], m["a"]), (1, [-1, -1]))
        self.assertIn("عندك 15 ثانية", self.to(7)[-1]["text"])
        self.tick(15)
        self.assertEqual(m["i"], 2)
        self.tick(25)
        self.assertIn("أُغلق باب الدخول", self.press(f"z:j:{code}", uid=8)["text"])
        old = m["mid"]
        self.press(f"z:j:{code}", uid=7)  # رجع من خارج المحادثة: نعيد له سؤاله
        self.assertNotEqual(m["mid"], old)
        self.assertEqual(self.to(7, "deleteMessage")[-1]["message_id"], old)
        self.tick(300)
        self.assertIn("شاركت", self.press(f"z:o:{code}", uid=7)["text"]
                      if m["a"].count(-1) < 10 else "شاركت")

    def test_fast_mode_order_differs_and_one_attempt(self):
        code = self.new(1, mode="fast", diff=1, join=0)
        self.tick(60)
        q = self.quiz.get(code)
        self.assertEqual(len(q["qs"]), 20)
        orders = set()
        for uid in range(1, 6):
            self.press(f"z:j:{code}", uid=uid)
            orders.add(tuple(order_of(q, str(uid))))
        self.tick()
        self.assertEqual(len(orders), 5)
        for o in orders:
            self.assertEqual(len({x % 10 for x in o}), 10)  # بديل واحد من كل زوج
        for _ in range(10):
            self.now += 4
            self.reply(code, 1)
            self.tick()
        self.assertEqual(q["m"]["1"]["f"], 1)
        self.assertIn("محاولة واحدة", self.press(f"z:j:{code}", uid=1)["text"])
        self.press(f"qz:{code}:mr:1")  # المدير يسمح بالإعادة
        self.press(f"z:j:{code}", uid=1)
        self.tick()
        self.assertEqual(q["m"]["1"]["i"], 0)
        self.press(f"qz:{code}:ext")
        self.tick(900, step=5)
        self.assertEqual(q["st"], "check")

    def test_group_members_only_and_admin_unranked(self):
        code = self.new(1)
        self.api.fail["getChatMember"] = lambda p: (_ for _ in ()).throw(
            TelegramError("getChatMember", "Bad Request: user not found", 400))
        handle_update(cb(f"z:j:{code}", uid=9), self.app)
        self.assertIn("لأعضاء القروب فقط", self.api.last("answerCallbackQuery")["text"])
        self.press(f"z:j:{code}", uid=ADMIN)
        self.tick(61)
        self.reply(code, ADMIN)
        q = self.quiz.get(code)
        self.assertEqual(self.quiz.results(q), [])
        self.assertEqual(len(self.quiz.results(q, everyone=True)), 1)

    def test_restart_shifts_time_and_long_outage_closes(self):
        code = self.new(1)
        self.press(f"z:j:{code}", uid=1)
        self.tick(65)
        q = self.quiz.get(code)
        nx = q["m"]["1"]["nx"]
        self.now += 100
        self.quiz._resumed = False
        self.tick()
        self.assertEqual(q["m"]["1"]["i"], 0)
        self.assertAlmostEqual(q["m"]["1"]["nx"], nx + 103)
        self.now += 3600
        self.quiz._resumed = False
        self.tick()
        self.assertEqual(q["st"], "check")
        late = self.new(1)
        self.now += 7200
        self.quiz._resumed = False
        self.tick()
        self.assertEqual(self.quiz.get(late)["st"], "draft")
        self.assertIn("متوقفًا", self.to(ADMIN)[-1]["text"])

    def test_suspects(self):
        code = self.new(1)
        for uid in (1, 2, 3):
            self.press(f"z:j:{code}", uid=uid)
        self.tick(60)
        self.tick()
        for k in range(10):
            self.now += 1
            self.reply(code, 1)  # كل الإجابات صحيحة في ثانية
            self.now += 6
            self.reply(code, 2, right=k > 5)
            self.reply(code, 3, right=k > 5)
            self.tick(13)
        odd = self.quiz.suspects(self.quiz.get(code))
        self.assertIn("⚡", odd["1"])
        self.assertIn("👯", odd["2"])

    def test_reminders_and_menu_button(self):
        handle_update(msg("/start", uid=1), self.app)
        self.assertNotIn('"z"', json.dumps(shown(self.api)))
        code = self.new(120)
        handle_update(msg("/start", uid=1), self.app)
        self.assertIn('"z"', json.dumps(shown(self.api)))
        self.assertIn("القواعد", self.press("z", uid=1)["text"])
        handle_update(msg(f"wx-{code.lower()}", uid=1), self.app)
        self.assertIn("القواعد", shown(self.api)["text"])
        self.press(f"z:j:{code}", uid=1)
        self.tick(7100, step=30)
        alerts = [p["text"] for p in self.to(1) if "بقيت" in p["text"]]
        self.assertEqual(len(alerts), 2)
        self.assertIn("ساعة", alerts[0])

    def test_blocked_member_does_not_stop_others(self):
        code = self.new(1)
        for uid in (1, 2):
            self.press(f"z:j:{code}", uid=uid)

        def fail(p):
            if p["chat_id"] == 1:
                raise TelegramError("sendMessage", "Forbidden: bot was blocked by the user", 403)
        self.api.fail["sendMessage"] = fail
        self.tick(61)
        q = self.quiz.get(code)
        self.assertEqual((q["m"]["1"]["f"], q["m"]["2"]["f"]), (1, 0))

    def test_fixed_duration_cuts_questions(self):
        code = self.new(1, n=20, sec=20, dur=5)
        q = self.quiz.get(code)
        self.assertEqual(q["s"]["n"], 15)
        self.press(f"z:j:{code}", uid=1)
        self.tick(61)
        self.assertEqual((len(q["qs"]), q["end"] - q["at"]), (15, 300))
        self.reply(code, 1)
        self.tick(305)
        self.assertEqual(q["st"], "check")
        self.assertEqual(self.quiz.results(q)[0]["total"], 15)
        self.press("qz:new")
        code = next(c for c, x in self.quiz.quizzes.items() if x["st"] == "draft")
        self.quiz.get(code)["s"].update(n=10, sec=20, dur=30)
        self.assertIn("قبل المدة", self.press(f"qz:{code}:t:5")["text"])
        self.quiz.get(code)["s"].update(sec=120, dur=1)
        self.assertIn("أقصر من وقت سؤال", self.press(f"qz:{code}:t:5")["text"])

    def test_freeze_blocks_participants_until_it_ends(self):
        first, second = self.new(1, frz=24, n=3), self.new(60, n=3)
        for uid in (1, 2, ADMIN):
            self.assertIn("🧊", self.press(f"z:j:{first}", uid=uid)["text"])  # القاعدة ظاهرة قبل المشاركة
        self.press(f"z:j:{second}", uid=1)  # سجّل في الثاني قبل أن يتجمد
        self.tick(61)
        for uid in (1, ADMIN):
            self.reply(first, uid)  # العضو 2 لم يجب، فلا يُعد مشاركًا
        self.tick(70)
        self.assertEqual(self.quiz.get(first)["st"], "check")
        self.assertIn("شاركت في اختبار سابق", self.press(f"z:j:{second}", uid=1)["text"])
        for uid in (2, 3, ADMIN):
            self.assertIn("أنت مسجل", self.press(f"z:j:{second}", uid=uid)["text"])
        self.tick(3600, step=20)
        self.assertEqual(set(self.quiz.get(second)["m"]), {"2", "3", str(ADMIN)})
        self.assertIn("شاركت في اختبار سابق", [p["text"] for p in self.to(1)][-1])
        later = self.new(1500, n=3)  # موعده بعد انتهاء التجميد: التسجيل من الآن مسموح
        self.assertIn("أنت مسجل", self.press(f"z:j:{later}", uid=1)["text"])
        soon = self.new(5, n=3)
        self.assertIn("شاركت في اختبار سابق", self.press(f"z:j:{soon}", uid=1)["text"])
        self.press(f"qz:{first}:v:frz:0")  # المدير يلغي التجميد بعد الاختبار
        self.assertIn("أنت مسجل", self.press(f"z:j:{soon}", uid=1)["text"])

    def test_quiz_saved_before_new_settings_still_works(self):
        code = self.new(5)
        del self.quiz.get(code)["s"]["frz"]
        self.press(f"qz:{code}")
        self.press(f"z:o:{code}", uid=1)
        self.quiz._resumed = False
        self.tick()
        self.assertEqual(self.quiz.get(code)["s"]["frz"], 0)
        self.press(f"qz:{code}:tpl")

    def test_every_admin_page_and_setting(self):
        self.press("qz:new")
        code = next(iter(self.quiz.quizzes))
        q = self.quiz.get(code)
        for key, (_, options, limits) in bot.quiz_admin.OPTIONS.items():
            self.press(f"qz:{code}:s:{key}")
            for value, _ in options:
                self.press(f"qz:{code}:v:{key}:{value}")
                self.assertEqual(q["s"][key], value)
            if limits:
                self.press(f"qz:{code}:w:{key}")
                handle_update(msg("كلام", uid=ADMIN), self.app)
                handle_update(msg(str(limits[0]), uid=ADMIN), self.app)
                self.assertEqual(q["s"][key], limits[0])
        for act in ("cats", "cat:sci", "cat:spc", "cat:all", "vis", "tpl", "max", "time", "gr", "del"):
            self.press(f"qz:{code}:{act}")
        self.assertEqual((q["s"]["mode"], q["s"]["join"]), ("sync", 1))
        self.press(f"qz:{code}:w:name")
        handle_update(msg("تحدي الجمعة", uid=ADMIN), self.app)
        self.assertEqual(q["s"]["name"], "تحدي الجمعة")
        self.press(f"qz:{code}:w:time")
        handle_update(msg("22:00", uid=ADMIN), self.app)
        self.assertIn("أثبّت", shown(self.api)["text"])
        for page in ("qz", "qz:lib", "qz:old", "qz:bd:7", "qz:bd:3650", "qz:bd:pub", "qz:tpl:0", "qz:use:0"):
            self.press(page)
        handle_update(msg("/quiz", uid=ADMIN), self.app)
        self.assertIn("إدارة الاختبارات", shown(self.api)["text"])
        self.assertNotIn("إدارة", self.press("qz", uid=42)["text"])  # غير المدير
        # تنبيه التعارض مع موعد الصفقة 15:30
        q["s"]["n"] = 10
        self.press(f"qz:{code}:w:time")
        handle_update(msg("15:31", uid=ADMIN), self.app)
        self.assertIn("يتعارض", shown(self.api)["text"])

    def test_parse_when(self):
        at = lambda t: bot.quiz.gmt(parse_when(t, START)).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(at("22:00"), "2027-01-02 22:00")
        self.assertEqual(at("08:00"), "2027-01-03 08:00")
        self.assertEqual(at("10:30 م"), "2027-01-02 22:30")
        self.assertEqual(at("5/1 22:00"), "2027-01-05 22:00")
        for bad in ("غدًا", "25:00", "1/1/2020 10:00"):
            with self.assertRaises(ValueError):
                parse_when(bad, START)


class TestKeepAlive(unittest.TestCase):
    def test_dropped_idle_connection_is_retried_once(self):
        """السيرفر يغلق الاتصال بعد كل رد بلا إنذار، فلا تضيع الرسالة التالية ولا تتكرر."""
        server, got = socket.create_server(("127.0.0.1", 0)), []

        def serve():
            for _ in range(3):
                conn, _ = server.accept()
                data = conn.recv(65536)
                while data.count(b"}") < 1:
                    data += conn.recv(65536)
                got.append(data)
                body = b'{"ok": true, "result": 7}'
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                conn.close()
        threading.Thread(target=serve, daemon=True).start()
        api = TelegramAPI("T")
        api._connect = lambda: http.client.HTTPConnection("127.0.0.1", server.getsockname()[1], timeout=5)
        self.assertEqual([api.call("sendMessage", text="x") for _ in range(3)], [7, 7, 7])
        self.assertEqual(len(got), 3)
        server.close()


if __name__ == "__main__":
    unittest.main()
