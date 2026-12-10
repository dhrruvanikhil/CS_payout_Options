"""Offline tests (no Plotline or GitHub calls): python -m unittest -v"""
import datetime as dt
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import admin
import rewards

IST = ZoneInfo("Asia/Kolkata")
Q1, Q2 = "6aba5a820ab1771abd70e974", "6aba5a8164144e8dd6ec5faa"


def cfg(**kw):
    c = {"timezone": "Asia/Kolkata", "day_start": "00:00", "rewards": {"full_score": 50, "other_score": 25},
         "quizzes": [{"name": "Quiz 1", "campaign_id": Q1, "questions": 3},
                     {"name": "Quiz 2", "campaign_id": Q2, "questions": 3}],
         "testers": []}
    c.update(kw)
    return rewards.check_config(c)


def ist(s):
    return dt.datetime.fromisoformat(s).replace(tzinfo=IST)


_event = [0]


def row(uid, quiz, attempt, text, when, answer="opt1"):
    """One export row, like production: answers to questions are options, feedback screens are SUBMIT."""
    _event[0] += 1
    answers = [{"value": "SUBMIT", "label": "SUBMIT"}] if "answer!" in text.lower() or not text else \
        [{"value": answer, "label": answer}]
    return {"userId": uid, "campaignId": quiz, "userResponseId": attempt, "questionText": text,
            "rowType": "quiz-response", "answers": answers, "score": 0, "isCompleted": False, "status": "ACTIVE",
            "eventId": f"e{_event[0]}", "time": int(ist(when).timestamp() * 1000)}


def attempt(uid, quiz, att, start, correct=(True, True, True), answered=3):
    """Rows of one attempt: each question, then its Correct/Incorrect screen, a minute apart."""
    t = ist(start)
    rows = []
    for i in range(answered):
        rows.append(row(uid, quiz, att, f"Question {i + 1}", (t + dt.timedelta(minutes=2 * i)).isoformat()))
        rows.append(row(uid, quiz, att, "Correct answer!" if correct[i] else "Incorrect answer!",
                        (t + dt.timedelta(minutes=2 * i + 1)).isoformat()))
    rows.append(row(uid, quiz, att, "", (t + dt.timedelta(minutes=2 * answered)).isoformat()))  # closing screen
    return rows


class Times(unittest.TestCase):
    def test_formats(self):
        want = ist("2026-09-29T21:05:39")
        self.assertEqual(rewards.parse_time("2026-09-29T21:05:39+0530", IST), want)
        self.assertEqual(rewards.parse_time("2026-09-29T21:05:39+05:30", IST), want)
        self.assertEqual(rewards.parse_time("2026-09-29 21:05:39", IST), want)  # no timezone: the config's
        self.assertEqual(rewards.parse_time("2026-09-29T15:35:39Z", IST), want)
        self.assertEqual(rewards.parse_time("2026-09-29T15:35:39.123Z", IST), want.replace(microsecond=123000))
        self.assertEqual(rewards.parse_time(int(want.timestamp() * 1000), IST), want)
        self.assertEqual(rewards.parse_time(str(int(want.timestamp())), IST), want)
        self.assertEqual(rewards.parse_time("29/09/2026 21:05:39", IST), want)
        self.assertIsNone(rewards.parse_time("yesterday", IST))
        self.assertIsNone(rewards.parse_time("", IST))

    def test_reward_day_midnight(self):
        c = cfg()
        self.assertEqual(rewards.reward_day(ist("2026-10-07T23:59:59"), c), dt.date(2026, 10, 7))
        self.assertEqual(rewards.reward_day(ist("2026-10-08T00:00:00"), c), dt.date(2026, 10, 8))
        self.assertEqual(rewards.reward_day(ist("2026-10-08T00:15:00"), c), dt.date(2026, 10, 8))

    def test_reward_day_custom_start(self):
        c = cfg(day_start="06:00")
        self.assertEqual(rewards.reward_day(ist("2026-10-08T05:59:00"), c), dt.date(2026, 10, 7))
        self.assertEqual(rewards.day_window(dt.date(2026, 10, 7), c),
                         (ist("2026-10-07T06:00"), ist("2026-10-08T06:00")))


class Trades(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def write(self, name, text):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_users_example_tab_separated(self):
        p = self.write("t.csv", "user_id\temail\ttrade_time\n"
                                "23c461a1-0e4c-44c7-a513-243d7259b652\tsomeone@example.com\t2026-09-29T21:05:39+0530\n")
        trades, warnings = rewards.read_trades([p], IST)
        self.assertEqual(trades, [("23c461a1-0e4c-44c7-a513-243d7259b652", "someone@example.com",
                                   ist("2026-09-29T21:05:39"))])
        self.assertEqual(warnings, [])

    def test_comma_bom_other_headers_bad_rows(self):
        p = self.write("t.csv", "﻿User ID,Email,Trade Time\nu1,a@x.com,2026-10-07 10:00:00\n"
                                "u2,b@x.com,not a time\n,c@x.com,2026-10-07 11:00:00\n\n")
        trades, warnings = rewards.read_trades([p], IST)
        self.assertEqual([t[0] for t in trades], ["u1"])
        self.assertIn("skipped 2 row(s)", warnings[0])

    def test_missing_column(self):
        p = self.write("t.csv", "user_id,email\nu1,a@x.com\n")
        with self.assertRaises(rewards.ReportError):
            rewards.read_trades([p], IST)

    def test_duplicates_across_files(self):
        a = self.write("a.csv", "user_id,email,trade_time\nu1,a@x.com,2026-10-07 10:00\n")
        b = self.write("b.csv", "user_id,email,trade_time\nu1,a@x.com,2026-10-07 10:00\n")
        self.assertEqual(len(rewards.read_trades([a, b], IST)[0]), 1)


class Completions(unittest.TestCase):
    def test_correct_count_and_time(self):
        rows = attempt("u1", Q1, "a1", "2026-10-07T10:00", correct=(True, False, True))
        done, st = rewards.build_completions(cfg(), rows)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["correct"], 2)
        self.assertEqual(done[0]["completed_at"], ist("2026-10-07T10:06"))
        self.assertEqual(st["missing_feedback"], 0)

    def test_unfinished_attempt_not_counted(self):
        done, st = rewards.build_completions(cfg(), attempt("u1", Q1, "a1", "2026-10-07T10:00", answered=2))
        self.assertEqual(done, [])
        self.assertEqual(st["unfinished"], 1)

    def test_lowercase_feedback_and_duplicates(self):
        rows = attempt("u1", Q1, "a1", "2026-10-07T10:00", correct=(False, False, False))
        rows[1]["questionText"] = "correct answer!"  # seen in production
        rows.append(dict(rows[1]))                     # duplicate event
        done, st = rewards.build_completions(cfg(), rows)
        self.assertEqual(done[0]["correct"], 1)
        self.assertEqual(st["skipped"]["duplicate row"], 1)

    def test_rich_text_and_look_alike_feedback(self):
        """Screen texts wrapped in HTML, with entities or full-width letters still count."""
        rows = attempt("u1", Q1, "a1", "2026-10-07T10:00", correct=(True, True, False))
        rows[1]["questionText"] = "<p><strong>Correct answer!</strong></p>"
        rows[3]["questionText"] = "Correct&nbsp;answer!"
        rows[5]["questionText"] = "<p>Ｉncorrect answer!</p>"
        rows[0]["questionText"] = "<p>Question 1</p>"
        done, st = rewards.build_completions(cfg(), rows)
        self.assertEqual(done[0]["correct"], 2)
        self.assertEqual(st["missing_feedback"], 0)
        self.assertEqual(st["kinds"][(0, "Correct answer!")], "correct-answer screen")
        self.assertIn("<strong>", st["examples"][(0, "Correct answer!")][2])

    def test_answers_spread_over_attempts_dont_complete(self):
        rows = attempt("u1", Q1, "a1", "2026-10-07T10:00", answered=2)
        rows += [row("u1", Q1, "a2", "Question 3", "2026-10-07T11:00")]
        self.assertEqual(rewards.build_completions(cfg(), rows)[0], [])

    def test_other_campaign_and_unreadable_time(self):
        rows = attempt("u1", "other", "a1", "2026-10-07T10:00")
        bad = attempt("u2", Q1, "a2", "2026-10-07T10:00")
        for r in bad:
            r["time"] = None
        done, st = rewards.build_completions(cfg(), rows + bad)
        self.assertEqual(done, [])
        self.assertTrue(st["skipped"]["another campaign"])
        self.assertTrue(st["skipped"]["no readable time"])


class Report(unittest.TestCase):
    def report(self, rows, trades, day="2026-10-07", **kw):
        c = cfg(**kw)
        done, _ = rewards.build_completions(c, rows)
        start, end = rewards.day_window(dt.date.fromisoformat(day), c)
        out, traded_only = rewards.compute_report(c, done, trades, start, end)
        return {r["user_id"]: r for r in out}, traded_only

    def test_rewards(self):
        rows = (attempt("full", Q1, "a", "2026-10-07T10:00")
                + attempt("two", Q1, "b", "2026-10-07T10:00", correct=(True, True, False))
                + attempt("zero", Q1, "c", "2026-10-07T10:00", correct=(False, False, False))
                + attempt("notrade", Q1, "d", "2026-10-07T10:00"))
        trades = [(u, f"{u}@x.com", ist("2026-10-07T20:00")) for u in ("full", "two", "zero", "nobody")]
        out, traded_only = self.report(rows, trades)
        self.assertEqual({u: r["reward"] for u, r in out.items()}, {"full": 50, "two": 25, "zero": 25, "notrade": 0})
        self.assertEqual(out["full"]["email"], "full@x.com")
        self.assertEqual(out["notrade"]["traded_same_day"], "no")
        self.assertEqual(out["notrade"]["email"], "")
        self.assertEqual(traded_only, 1)

    def test_trade_on_another_day_doesnt_count(self):
        rows = attempt("u1", Q1, "a", "2026-10-07T23:50")
        out, _ = self.report(rows, [("u1", "", ist("2026-10-08T00:10"))])
        self.assertEqual(out["u1"]["reward"], 0)

    def test_users_timing_examples(self):
        """Completed 23:50 on 7th: 7th's report. Completed 00:15 on 8th: 8th's report, not 7th's."""
        rows = attempt("late", Q1, "a", "2026-10-07T23:50") + attempt("after", Q1, "b", "2026-10-08T00:15")
        trades = [("late", "", ist("2026-10-07T12:00")), ("after", "", ist("2026-10-08T09:00"))]
        out7, _ = self.report(rows, trades, day="2026-10-07")
        out8, _ = self.report(rows, trades, day="2026-10-08")
        self.assertEqual(set(out7), {"late"})
        self.assertEqual(out7["late"]["reward"], 50)
        self.assertEqual(set(out8), {"after"})
        self.assertEqual(out8["after"]["reward"], 50)

    def test_one_reward_per_day_first_quiz(self):
        rows = (attempt("u1", Q1, "a", "2026-10-07T09:00", correct=(True, False, False))
                + attempt("u1", Q2, "b", "2026-10-07T10:00"))
        out, _ = self.report(rows, [("u1", "", ist("2026-10-07T12:00"))])
        self.assertEqual(len(out), 1)
        self.assertEqual((out["u1"]["quiz"], out["u1"]["reward"]), ("Quiz 1", 25))

    def test_testers_left_out(self):
        rows = attempt("t1", Q1, "a", "2026-10-07T09:00")
        out, traded_only = self.report(rows, [("t1", "", ist("2026-10-07T12:00"))], testers=["t1"])
        self.assertEqual((out, traded_only), ({}, 0))

    def test_trade_after_quiz(self):
        rows = attempt("u1", Q1, "a", "2026-10-07T15:00")
        trades = [("u1", "", ist("2026-10-07T12:00"))]
        self.assertEqual(self.report(rows, trades)[0]["u1"]["reward"], 50)
        self.assertEqual(self.report(rows, trades, trade_after_quiz=True)[0]["u1"]["reward"], 0)

    def test_make_reports_writes_csv_and_summary(self):
        c = cfg()
        rows = attempt("u1", Q1, "a", "2026-10-07T10:00")
        windows = rewards.day_windows([dt.date(2026, 10, 7)], c)
        cwd = os.getcwd()
        d = tempfile.mkdtemp()
        try:
            os.chdir(d)
            lines, paths = rewards.make_reports(c, windows, [("u1", "u1@x.com", ist("2026-10-07T11:00"))],
                                                ist("2026-10-09T00:00"), "https://x", fetch=lambda *_: rows)
            with open(paths[0]) as f:
                text = f.read().splitlines()
        finally:
            os.chdir(cwd)
            shutil.rmtree(d)
        self.assertEqual(paths, ["reports/rewards_2026-10-07.csv"])
        self.assertEqual(text[0].split(","), rewards.REPORT_COLUMNS)
        self.assertEqual(text[1], "2026-10-07,u1,u1@x.com,Quiz 1,3,3,2026-10-07 10:06:00,yes,2026-10-07 11:00:00,50")
        summary = "\n".join(lines)
        self.assertIn("Rs. 50", summary)
        self.assertNotIn("isn't over yet", summary)

    def test_summary_warns_when_day_not_over(self):
        c = cfg()
        windows = rewards.day_windows([dt.date(2026, 10, 7)], c)
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(d)
            lines, _ = rewards.make_reports(c, windows, [], ist("2026-10-08T00:20"), "", fetch=lambda *_: [])
        finally:
            os.chdir(cwd)
            shutil.rmtree(d)
        self.assertIn("isn't over yet", "\n".join(lines))

    def test_warnings_and_details(self):
        c = cfg()
        rows = attempt("u1", Q1, "a", "2026-10-05T10:00", correct=(False, False, False))
        windows = rewards.day_windows([dt.date(2026, 10, 5)], c)
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(d)
            lines, _ = rewards.make_reports(c, windows, [("u1", "", ist("2026-09-29T11:00"))],
                                            ist("2026-10-07T00:00"), "", fetch=lambda *_: rows)
        finally:
            os.chdir(cwd)
            shutil.rmtree(d)
        text = "\n".join(lines)
        self.assertIn("No uploaded trades fall in this window", text)
        self.assertIn("29 Sep 2026", text)
        self.assertIn("Nobody has a correct answer", text)
        self.assertIn("“Incorrect answer!”: 3 rows, counted as **incorrect-answer screen**", text)
        self.assertIn("“Question 1”: 1 rows, counted as **question**", text)

    def test_custom_range(self):
        c = cfg()
        (title, label, start, end), = rewards.range_window("2026-10-07 06:00", "2026-10-08 06:00", c)
        self.assertEqual(label, "2026-10-07_0600_to_2026-10-08_0600")
        self.assertEqual((start, end), (ist("2026-10-07T06:00"), ist("2026-10-08T06:00")))
        with self.assertRaises(rewards.ReportError):
            rewards.range_window("2026-10-08 06:00", "2026-10-07 06:00", c)

    def test_no_quizzes(self):
        with self.assertRaises(rewards.ReportError):
            rewards.make_reports(cfg(quizzes=[]), [], [], ist("2026-10-09T00:00"), "", fetch=lambda *_: [])


def form(action, **fields):
    body = f"### What do you want to do?\n\n{action}\n\n"
    for k, v in fields.items():
        body += f"### {k}\n\n{v or '_No response_'}\n\n"
    return body


class Admin(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        os.close(fd)
        c = admin.read_config(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"))
        c["quizzes"], c["testers"] = [], []  # start empty, whatever the live config holds
        admin.write_config(self.path, c)

    def tearDown(self):
        os.remove(self.path)

    def apply(self, body):
        return admin.apply_request(body, self.path)

    def test_add_and_remove_quiz(self):
        self.apply(form("Add a quiz", **{"Quiz name": "Quiz 1", "Plotline campaign ID": Q1,
                                         "Number of questions": "3"}))
        self.apply(form("Add a quiz", **{"Quiz name": "Quiz 2", "Plotline campaign ID": Q2,
                                         "Number of questions": "3"}))
        c = rewards.load_config(self.path)
        self.assertEqual([(q["name"], q["campaign_id"], q["questions"]) for q in c["quizzes"]],
                         [("Quiz 1", Q1, 3), ("Quiz 2", Q2, 3)])
        with self.assertRaises(admin.UserError):  # same ID twice
            self.apply(form("Add a quiz", **{"Quiz name": "X", "Plotline campaign ID": Q1,
                                             "Number of questions": "3"}))
        with self.assertRaises(admin.UserError):  # not confirmed
            self.apply(form("Remove a quiz", Quiz="1", Confirm="- [ ] Yes, remove this quiz"))
        self.apply(form("Remove a quiz", Quiz="quiz 1", Confirm="- [X] Yes, remove this quiz"))
        self.assertEqual([q["name"] for q in rewards.load_config(self.path)["quizzes"]], ["Quiz 2"])

    def test_add_quiz_needs_question_count(self):
        with self.assertRaises(admin.UserError):
            self.apply(form("Add a quiz", **{"Quiz name": "Q", "Plotline campaign ID": Q1,
                                             "Number of questions": "0"}))

    def test_testers(self):
        self.apply(form("Change testers", **{"Add these user IDs": "a1, b2\nc3", "Remove these user IDs": ""}))
        self.apply(form("Change testers", **{"Add these user IDs": "", "Remove these user IDs": "b2"}))
        self.assertEqual(rewards.load_config(self.path)["testers"], ["a1", "c3"])
        with self.assertRaises(admin.NoChange):
            self.apply(form("Change testers", **{"Add these user IDs": "a1", "Remove these user IDs": ""}))

    def test_settings(self):
        reply, _ = self.apply(form("Change settings", **{
            "Reward when all answers are correct (Rs.)": "100", "Reward otherwise (Rs.)": "",
            "Reward day starts at": "6:00", "Which trades count?": "Only after the quiz was completed"}))
        c = rewards.load_config(self.path)
        self.assertEqual(c["rewards"], {"full_score": 100, "other_score": 25})
        self.assertEqual(c["_day_start"], dt.time(6, 0))
        self.assertTrue(c["trade_after_quiz"])
        self.assertIn("Rs. 100", reply)
        with self.assertRaises(admin.UserError):
            self.apply(form("Change settings", **{"Reward day starts at": "25:00"}))
        with self.assertRaises(admin.UserError):
            self.apply(form("Change settings", **{"Which trades count?": "Keep as it is"}))

    def test_config_comments_kept(self):
        self.apply(form("Change testers", **{"Add these user IDs": "a1", "Remove these user IDs": ""}))
        with open(self.path) as f:
            self.assertIn("# trade_after_quiz", f.read())

    def test_report_inputs(self):
        f = admin.parse_form(form("Make a report", **{"Reward day": "07/10/2026", "From": "", "To": ""}))
        self.assertEqual(admin.request_kind(f), "report")
        self.assertEqual(admin.report_inputs(f), ("2026-10-07", "", ""))
        f = admin.parse_form(form("Make a report", **{"Reward day": "", "From": "2026-10-07 06:00",
                                                      "To": "2026-10-08 06:00"}))
        self.assertEqual(admin.report_inputs(f), ("", "2026-10-07 06:00", "2026-10-08 06:00"))
        with self.assertRaises(admin.UserError):
            admin.report_inputs(admin.parse_form(form("Make a report", **{"Reward day": "", "From": "x", "To": ""})))

    def test_dashboard_renders(self):
        os.environ.setdefault("GITHUB_REPOSITORY", "me/repo")
        text = admin.render_dashboard(cfg())
        self.assertIn(f"`{Q1}`", text)
        self.assertIn("Rs. 50", text)
        self.assertIn("/upload/main/uploads", text)


class UploadRun(unittest.TestCase):
    """rewards.run after an upload: reports the days in the new file only."""

    def test_days_from_new_file(self):
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(d)
            os.makedirs("uploads")
            with open("uploads/old.csv", "w") as f:
                f.write("user_id,email,trade_time\nu1,a@x.com,2026-10-05 10:00\n")
            with open("uploads/new.csv", "w") as f:
                f.write("user_id,email,trade_time\nu1,a@x.com,2026-10-07 10:00\nu2,,2026-10-08 00:05\n")
            c = admin.read_config(os.path.join(cwd, "config.yaml"))
            c["quizzes"] = [{"name": "Quiz 1", "campaign_id": Q1, "questions": 3}]
            admin.write_config("config.yaml", c)
            args = SimpleNamespace(config="config.yaml", date_from=None, date_to=None, day=None,
                                   before="abc", after="def", link_base="")
            with mock.patch.object(rewards, "changed_uploads", return_value=["uploads/new.csv"]), \
                    mock.patch.object(rewards, "fetch_rows", return_value=attempt("u1", Q1, "a", "2026-10-07T09:00")):
                lines, paths = rewards.run(args, now=ist("2026-10-09T09:00"))
            with open(paths[0]) as f:
                day7 = f.read().splitlines()
        finally:
            os.chdir(cwd)
            shutil.rmtree(d)
        self.assertEqual(paths, ["reports/rewards_2026-10-07.csv", "reports/rewards_2026-10-08.csv"])
        self.assertIn("`uploads/new.csv`", lines[0])
        self.assertTrue(day7[1].endswith(",yes,2026-10-07 10:00:00,50"))

    def test_push_without_csv_does_nothing(self):
        args = SimpleNamespace(config="config.yaml", date_from=None, date_to=None, day=None,
                               before="abc", after="def", link_base="")
        with mock.patch.object(rewards, "changed_uploads", return_value=[]):
            self.assertEqual(rewards.run(args), (None, []))


if __name__ == "__main__":
    unittest.main()
