#!/usr/bin/env python3
"""
Quiz reward reports.

For a reward day (or any time range) it:
  1. Pulls quiz answers for the quizzes in config.yaml from Plotline's Export Data API V2
     (`GET /api/v2/export/quizzes`).
  2. Finds who completed a quiz (answered all its questions in one attempt), how many answers were correct
     (Plotline's `score` is always 0, so it counts the "Correct answer!" screens of the attempt) and when.
  3. Matches them with the trades CSVs uploaded to uploads/: a user is rewarded when they completed a quiz and
     traded within the same reward day. One reward per user per day, for their first completed quiz that day.
  4. Writes reports/rewards_<day>.csv plus a summary for the GitHub issue.
"""
import argparse
import csv
import datetime as dt
import glob
import html
import io
import logging
import os
import re
import subprocess
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

import yaml

BASE = "https://api.plotline.so"
EXPORT_PAGE = 100000          # docs: max limit
EXPORT_DELAY = dt.timedelta(minutes=30)  # the export never returns the newest 30 minutes
LOOKBACK = dt.timedelta(days=1)          # an attempt finished in the window may have started before it
CONFIG = "config.yaml"
UPLOADS = "uploads"
REPORTS = "reports"
SUMMARY_FILE = "reply.md"
UTC = dt.timezone.utc
# Plotline quizzes show a feedback screen after each question (seen in production). They aren't questions;
# the "Correct answer!" ones tell us the answer before it was right.
DEFAULT_CORRECT = ["Correct answer!"]
DEFAULT_INCORRECT = ["Incorrect answer!"]
# Non-question screens are "answered" by pressing their button (seen in production: value SUBMIT).
BUTTON_VALUES = {"submit", "next", "continue", "done", "close", "ok", "skip"}
# Accepted column names in the trades CSV (compared lower-case, spaces and dashes as underscores).
USER_COLUMNS = ("user_id", "userid", "distinct_id", "uid", "user")
EMAIL_COLUMNS = ("email", "email_id", "emailid", "email_address", "mail")
TIME_COLUMNS = ("trade_time", "tradetime", "traded_at", "trade_timestamp", "timestamp", "time", "created_at")
REPORT_COLUMNS = ["reward_day", "user_id", "email", "quiz", "correct_answers", "total_questions",
                  "completed_at", "traded_same_day", "trade_time", "reward"]
TIME_FORMATS = ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rewards")


class ReportError(Exception):
    """A problem the person running the report can fix; shown to them as-is."""


# ----------------------------------------------------------------- config
def parse_clock(value, label):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ReportError(f"{label}: `{value}` should be a time like `00:00` (24-hour clock).")
    return dt.time(int(m.group(1)), int(m.group(2)))


def load_config(path=CONFIG):
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    return check_config(cfg)


def check_config(cfg):
    """Validates config.yaml and adds computed keys (starting with _)."""
    cfg["_tz"] = ZoneInfo(str(cfg.get("timezone") or "Asia/Kolkata"))
    cfg["_day_start"] = parse_clock(cfg.get("day_start") or "00:00", "day_start")
    rewards = cfg.get("rewards") or {}
    for k in ("full_score", "other_score"):
        if not isinstance(rewards.get(k), int) or rewards[k] < 0:
            raise ReportError(f"rewards.{k} should be a whole number of rupees.")
    cfg["rewards"] = rewards
    quizzes = cfg.get("quizzes") or []
    seen = set()
    for i, q in enumerate(quizzes):
        cid = str(q.get("campaign_id") or "").strip()
        if not cid:
            raise ReportError(f"Quiz {i + 1} has no campaign_id.")
        if cid in seen:
            raise ReportError(f"Plotline campaign `{cid}` is listed twice.")
        seen.add(cid)
        n = q.get("questions")
        if not isinstance(n, int) or n < 1:
            raise ReportError(f"Quiz {q.get('name') or i + 1}: questions should be a whole number of at least 1.")
        q["campaign_id"] = cid
        q.setdefault("name", f"Quiz {i + 1}")
    cfg["quizzes"] = quizzes
    cfg["testers"] = [str(t) for t in cfg.get("testers") or []]
    cfg["trade_after_quiz"] = bool(cfg.get("trade_after_quiz"))
    return cfg


# ----------------------------------------------------------------- times
def parse_time(value, default_tz):
    """Timestamp from the export or a CSV: epoch seconds/milliseconds or a date-time text. Returns an aware
    datetime, or None if it can't be read. Text without a timezone is taken to be in default_tz."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or re.fullmatch(r"\s*\d{9,}(\.\d+)?\s*", str(value)):
        x = float(value)
        return dt.datetime.fromtimestamp(x / 1000 if x > 1e11 else x, UTC)
    s = str(value).strip()
    if not s:
        return None
    s = re.sub(r"\s*(Z|UTC|GMT)$", "+00:00", s, flags=re.I)
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)          # +0530 -> +05:30
    s = re.sub(r"(\.\d{1,6})\d*(?=[+-]\d{2}:\d{2}$|$)", lambda m: m.group(1).ljust(7, "0"), s)  # 3.9 wants 3/6 digits
    t = None
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        for fmt in TIME_FORMATS:
            try:
                t = dt.datetime.strptime(s, fmt)
                break
            except ValueError:
                pass
    if t is None:
        return None
    return t if t.tzinfo else t.replace(tzinfo=default_tz)


def fmt_local(t, tz):
    return t.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if t else ""


def day_window(day, cfg):
    """[start, end) of a reward day: from day_start on `day` to day_start the next day."""
    start = dt.datetime.combine(day, cfg["_day_start"]).replace(tzinfo=cfg["_tz"])
    return start, start + dt.timedelta(days=1)


def reward_day(t, cfg):
    """The reward day a moment falls in."""
    local = t.astimezone(cfg["_tz"])
    d = local.date()
    return d - dt.timedelta(days=1) if local.time() < cfg["_day_start"] else d


# ----------------------------------------------------------------- trades CSVs
def header_key(h):
    return re.sub(r"[\s-]+", "_", str(h).strip().lstrip("﻿").lower())


def pick_column(headers, names, label, path, required=True):
    keys = [header_key(h) for h in headers]
    for name in names:
        if name in keys:
            return keys.index(name)
    if required:
        raise ReportError(f"`{path}`: couldn't find the {label} column. The first row should be the column names, "
                          f"e.g. `user_id,email,trade_time` (found: {', '.join(headers) or 'nothing'}).")
    return None


def read_trades(paths, tz):
    """[(user_id, email, trade time)] from the uploaded CSVs (comma, tab or semicolon separated), plus warnings."""
    trades, warnings = [], []
    for path in paths:
        with open(path, encoding="utf-8-sig", newline="") as f:
            text = f.read()
        if not text.strip():
            warnings.append(f"`{path}` is empty.")
            continue
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
        except csv.Error:
            dialect = csv.excel
        rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
        headers = [h.strip() for h in rows[0]]
        ui = pick_column(headers, USER_COLUMNS, "user ID", path)
        ti = pick_column(headers, TIME_COLUMNS, "trade time", path)
        ei = pick_column(headers, EMAIL_COLUMNS, "email", path, required=False)
        bad = []
        for n, r in enumerate(rows[1:], start=2):
            uid = r[ui].strip() if ui < len(r) else ""
            t = parse_time(r[ti], tz) if ti < len(r) else None
            if not uid or t is None:
                bad.append(n)
                continue
            email = r[ei].strip() if ei is not None and ei < len(r) else ""
            trades.append((uid, email, t))
        if bad:
            shown = ", ".join(map(str, bad[:10])) + (" …" if len(bad) > 10 else "")
            warnings.append(f"`{path}`: skipped {len(bad)} row(s) without a user ID or a readable trade time "
                            f"(rows {shown}). Times like `2026-09-29T21:05:39+0530` or `2026-09-29 21:05:39` work.")
        log.info("%s: %d trades", path, len(rows) - 1 - len(bad))
    return sorted(set(trades), key=lambda x: (x[2], x[0])), warnings


def upload_files():
    files = []
    for ext in ("csv", "tsv", "txt"):
        files += glob.glob(os.path.join(UPLOADS, "**", f"*.{ext}"), recursive=True)
    return sorted(files)


def changed_uploads(before, after):
    """Upload files added or changed between two commits (all of them if `before` isn't usable)."""
    if before and set(before) != {"0"}:
        r = subprocess.run(["git", "diff", "--name-only", "-z", "--diff-filter=AMR", before, after, "--", UPLOADS],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return sorted(p for p in r.stdout.split("\0") if p and p in set(upload_files()))
    return upload_files()


# ----------------------------------------------------------------- export
def http_get(url, headers, params):
    import requests  # only needed for real runs; the tests don't call Plotline
    for attempt in range(6):
        r = requests.get(url, headers=headers, params=params, timeout=60)
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After", 2 ** attempt))
            log.warning("429 rate limited, sleeping %ss", wait)
            time.sleep(wait)
            continue
        if r.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        if r.status_code in (401, 403):
            raise ReportError("Plotline didn't accept the API secret. An admin needs to update the "
                              "`PLOTLINE_API_SECRET` secret in the repository settings.")
        if r.status_code >= 400:
            raise ReportError(f"Plotline returned HTTP {r.status_code}: {r.text[:300]}")
        return r.json()
    raise ReportError("Plotline kept failing after several retries. Try again later.")


def fetch_rows(cfg, start, end):
    secret = os.environ.get("PLOTLINE_API_SECRET")
    if not secret:
        raise ReportError("The `PLOTLINE_API_SECRET` secret isn't set. Add it under Settings → Secrets and "
                          "variables → Actions.")
    params = {"startTime": int(start.timestamp() * 1000), "endTime": int(end.timestamp() * 1000),
              "limit": EXPORT_PAGE, "campaignIds": ",".join(q["campaign_id"] for q in cfg["quizzes"])}
    headers = {"api-secret": secret, "Content-Type": "application/json"}
    count, cursor = 0, None
    while True:
        body = http_get(f"{BASE}/api/v2/export/quizzes", headers, {**params, "cursor": cursor} if cursor else params)
        page = body.get("data", [])
        count += len(page)
        yield from page
        pg = body.get("pagination", {})
        if not pg.get("hasMore"):
            break
        cursor = pg["nextCursor"]
    log.info("Exported %d quiz rows", count)


# ----------------------------------------------------------------- completions
def clean_text(text):
    """Screen text as shown: HTML tags and entities removed (Plotline texts can be rich text), spaces collapsed."""
    return " ".join(re.sub(r"<[^>]*>", " ", html.unescape(str(text or ""))).split())


def text_key(text):
    """Loose form of a screen text for matching: letters and digits only, any case, look-alike forms unified."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", clean_text(text)).casefold() if ch.isalnum())


def button_only(row):
    answers = row.get("answers")
    if not isinstance(answers, list) or not answers:
        return False
    values = [str(a.get("value") if isinstance(a, dict) else a).strip().casefold() for a in answers]
    return all(v in BUTTON_VALUES for v in values)


def build_completions(cfg, rows):
    """Completed attempts: [{user_id, quiz (index), completed_at, correct}], plus stats for the summary.

    An attempt (`userResponseId`) is completed once all `questions` of its quiz were answered in it. Its time is
    the last row of the attempt; its correct answers are its "Correct answer!" screens (at most `questions`)."""
    by_campaign = {q["campaign_id"]: i for i, q in enumerate(cfg["quizzes"])}
    correct = {text_key(t) for t in cfg.get("correct_texts") or DEFAULT_CORRECT}
    incorrect = {text_key(t) for t in cfg.get("incorrect_texts") or DEFAULT_INCORRECT}
    attempts = defaultdict(lambda: {"questions": set(), "correct": 0, "feedback": 0, "last": None})
    st = {"rows": 0, "skipped": Counter(), "time_examples": [], "fields": set(),
          "texts": [Counter() for _ in cfg["quizzes"]], "kinds": {}, "examples": {}}
    seen = set()
    for r in rows:
        st["rows"] += 1
        if st["rows"] <= 50:
            st["fields"].update(r.keys())
        event = r.get("eventId")
        if event is not None:
            if event in seen:
                st["skipped"]["duplicate row"] += 1
                continue
            seen.add(event)
        qi = by_campaign.get(str(r.get("campaignId")))
        if qi is None:
            st["skipped"]["another campaign"] += 1
            continue
        if not r.get("userId"):
            st["skipped"]["no user ID"] += 1
            continue
        if r.get("rowType") != "quiz-response" and not r.get("answers"):
            st["skipped"]["not a quiz answer (show/click)"] += 1
            continue
        t = parse_time(r.get("time"), UTC)
        if len(st["time_examples"]) < 2:
            st["time_examples"].append(repr(r.get("time")))
        if t is None:
            st["skipped"]["no readable time"] += 1
            continue
        a = attempts[(str(r["userId"]), qi, str(r.get("userResponseId") or "-"))]
        a["last"] = max(a["last"], t) if a["last"] else t
        raw = r.get("questionText")
        text = clean_text(raw)
        key = text_key(raw)
        if key in correct:
            a["correct"] += 1
            a["feedback"] += 1
            kind = "correct-answer screen"
        elif key in incorrect:
            a["feedback"] += 1
            kind = "incorrect-answer screen"
        elif key and not button_only(r):
            a["questions"].add(key)
            kind = "question"
        else:
            kind = "other screen, ignored"
        label = text[:80] or "(no question text)"
        st["texts"][qi][label] += 1
        st["kinds"][(qi, label)] = kind
        st["examples"].setdefault((qi, label), (str(r.get("answers"))[:70], str(r.get("labels"))[:50],
                                                ascii(raw)[:120]))
    done, st["missing_feedback"], st["unfinished"] = [], 0, 0
    for (uid, qi, _), a in attempts.items():
        need = cfg["quizzes"][qi]["questions"]
        if len(a["questions"]) < need:
            st["unfinished"] += 1
            continue
        st["missing_feedback"] += a["feedback"] < need
        done.append({"user_id": uid, "quiz": qi, "completed_at": a["last"], "correct": min(a["correct"], need)})
    log.info("Rows %d, completed attempts %d, unfinished %d, skipped %s, time examples %s",
             st["rows"], len(done), st["unfinished"], dict(st["skipped"]), st["time_examples"])
    return done, st


# ----------------------------------------------------------------- report
def compute_report(cfg, completions, trades, start, end):
    """Report rows for [start, end): every user (testers left out) who completed a quiz in it, with their first
    completed quiz, whether they also traded in it, and their reward."""
    testers = set(cfg["testers"])
    first = {}
    for c in sorted(completions, key=lambda c: (c["completed_at"], c["quiz"])):
        if start <= c["completed_at"] < end and c["user_id"] not in testers and c["user_id"] not in first:
            first[c["user_id"]] = c
    emails, traded_in_window = {}, defaultdict(list)
    for uid, email, t in trades:  # sorted by time, so the latest email wins
        if email:
            emails[uid] = email
        if start <= t < end:
            traded_in_window[uid].append(t)
    out = []
    for uid, c in first.items():
        q = cfg["quizzes"][c["quiz"]]
        ts = [t for t in traded_in_window.get(uid, []) if not cfg["trade_after_quiz"] or t >= c["completed_at"]]
        full = c["correct"] >= q["questions"]
        reward = (cfg["rewards"]["full_score"] if full else cfg["rewards"]["other_score"]) if ts else 0
        out.append({"user_id": uid, "email": emails.get(uid, ""), "quiz": q["name"], "correct_answers": c["correct"],
                    "total_questions": q["questions"], "completed_at": c["completed_at"],
                    "traded_same_day": "yes" if ts else "no", "trade_time": ts[0] if ts else None,
                    "reward": reward, "full": full})
    out.sort(key=lambda r: (-r["reward"], r["completed_at"], r["user_id"]))
    traded_only = sum(1 for u in traded_in_window if u not in first and u not in testers)
    return out, traded_only


def write_report(path, rows, label, tz):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        for r in rows:
            w.writerow([label, r["user_id"], r["email"], r["quiz"], r["correct_answers"], r["total_questions"],
                        fmt_local(r["completed_at"], tz), r["traded_same_day"], fmt_local(r["trade_time"], tz),
                        r["reward"]])


def rupees(n):
    return f"Rs. {n:,}"


def describe_window(start, end, tz):
    s, e = start.astimezone(tz), end.astimezone(tz)
    return f"{s:%d %b %Y %H:%M} → {e:%d %b %Y %H:%M} ({tz.key})"


def report_summary(cfg, title, path, rows, traded_only, start, end, now, link, trades=()):
    tz, rw = cfg["_tz"], cfg["rewards"]
    paid = [r for r in rows if r["reward"]]
    full = sum(1 for r in paid if r["full"])
    total = sum(r["reward"] for r in paid)
    lines = [f"#### 📄 {title}", "",
             f"Window: {describe_window(start, end, tz)}", "",
             f"- Completed a quiz: **{len(rows)}** user{'s' if len(rows) != 1 else ''}",
             f"- Also traded in the window: **{len(paid)}** → **{rupees(total)}** "
             f"({full} × {rupees(rw['full_score'])} all correct, {len(paid) - full} × {rupees(rw['other_score'])})",
             f"- Traded but didn't complete a quiz: {traded_only} (not in the file)", "",
             f"⬇️ **[{os.path.basename(path)}]({link})** (open it, then click the download button ⬇ at the top right "
             "of the file)"]
    if not any(start <= t < end for _, _, t in trades):
        days = sorted({reward_day(t, cfg) for _, _, t in trades})
        have = ", ".join(f"{d:%d %b %Y}" for d in days[:10]) + (" …" if len(days) > 10 else "") or "no files yet"
        lines += ["", f"⚠️ **No uploaded trades fall in this window**, so nobody can get a reward. The files in "
                      f"`{UPLOADS}/` have trades on: {have}. Upload the trades file for this day, then make the "
                      "report again."]
    if rows and not any(r["correct_answers"] for r in rows):
        lines += ["", "⚠️ **Nobody has a correct answer.** The tool counts the quiz's \"Correct answer!\" screens; "
                      "if these quizzes word it differently, see *What Plotline sent* below and tell an admin."]
    if now < end + EXPORT_DELAY:
        lines += ["", f"⚠️ This window isn't over yet, or ended less than 30 minutes ago (Plotline's export leaves "
                      f"out the newest 30 minutes). Make the report again after "
                      f"{(end + EXPORT_DELAY).astimezone(tz):%d %b %H:%M} for the full numbers."]
    return lines


def make_reports(cfg, windows, trades, now, link_base, fetch=None):
    """windows: [(title, file label, start, end)]. Returns (summary lines, report paths)."""
    if not cfg["quizzes"]:
        raise ReportError("No quizzes are set up yet. Add them with the ➕ form first.")
    start = min(w[2] for w in windows) - LOOKBACK
    end = min(max(w[3] for w in windows), now)
    completions, st = build_completions(cfg, (fetch or fetch_rows)(cfg, start, end))
    lines, paths = [], []
    for title, label, w_start, w_end in windows:
        rows, traded_only = compute_report(cfg, completions, trades, w_start, w_end)
        path = os.path.join(REPORTS, f"rewards_{label}.csv")
        write_report(path, rows, label, cfg["_tz"])
        paths.append(path)
        lines += report_summary(cfg, title, path, rows, traded_only, w_start, w_end, now, f"{link_base}/{path}",
                                trades)
        lines.append("")
    notes = []
    if st["missing_feedback"]:
        notes.append(f"{st['missing_feedback']} completed attempt(s) are missing a Correct/Incorrect answer screen "
                     "(e.g. the app was closed on the last one), so their correct answers may be counted low.")
    if st["skipped"].get("no readable time"):
        notes.append(f"{st['skipped']['no readable time']} quiz answer(s) had no readable time and were left out "
                     f"(examples: {', '.join(st['time_examples'])}). Share this with an admin.")
    if cfg["testers"]:
        notes.append(f"Testers ({len(cfg['testers'])}) are left out.")
    if cfg["trade_after_quiz"]:
        notes.append("Only trades made after the quiz was completed count.")
    lines += [f"<sub>{' '.join(notes)}</sub>"] if notes else []
    return lines + plotline_details(cfg, st), paths


def plotline_details(cfg, st):
    """Collapsed section: what the export contained and how each screen was counted, to check the rules."""
    lines = ["", "<details><summary>What Plotline sent (for an admin)</summary>", "",
             f"{st['rows']} rows; skipped: {dict(st['skipped']) or 'none'}; unfinished attempts: {st['unfinished']}; "
             f"time examples: {', '.join(st['time_examples']) or '-'}", "",
             f"Fields: {', '.join(f'`{f}`' for f in sorted(st['fields'])) or '-'}", ""]
    for qi, q in enumerate(cfg["quizzes"]):
        lines += [f"**{q['name']}** screens:", ""]
        for label, n in st["texts"][qi].most_common(15):
            answers, labels, raw = st["examples"][(qi, label)]
            lines.append(f"- “{label}”: {n} rows, counted as **{st['kinds'][(qi, label)]}** "
                         f"(raw text `{raw.replace('`', chr(39))}`, e.g. answers `{answers}`, labels `{labels}`)")
        lines += ["- _no rows_"] if not st["texts"][qi] else []
        lines.append("")
    return lines + ["</details>"]


def day_windows(days, cfg):
    out = []
    for d in sorted(set(days)):
        start, end = day_window(d, cfg)
        out.append((f"Rewards for {d:%a %d %b %Y}", d.isoformat(), start, end))
    return out


def range_window(frm, to, cfg):
    tz = cfg["_tz"]
    start, end = parse_time(frm, tz), parse_time(to, tz)
    if start is None or end is None:
        raise ReportError("**From** and **To** should be date-times like `2026-10-07 00:00`.")
    if end <= start:
        raise ReportError("**To** should be after **From**.")
    s, e = start.astimezone(tz), end.astimezone(tz)
    return [(f"Rewards for {s:%d %b %H:%M} → {e:%d %b %Y %H:%M}", f"{s:%Y-%m-%d_%H%M}_to_{e:%Y-%m-%d_%H%M}",
             start, end)]


def run(args, now=None):
    cfg = load_config(args.config)
    now = now or dt.datetime.now(UTC)
    trades, warnings = read_trades(upload_files(), cfg["_tz"])
    if args.date_from or args.date_to:
        windows = range_window(args.date_from, args.date_to, cfg)
    elif args.day:
        windows = day_windows([dt.date.fromisoformat(d) for d in args.day], cfg)
    else:  # after an upload: every reward day that the new files have trades in
        files = changed_uploads(args.before, args.after or "HEAD")
        if not files:
            return None, []  # e.g. only a README changed: nothing to report
        new, file_warnings = read_trades(files, cfg["_tz"])
        if not new:
            raise ReportError(f"No trades could be read from {', '.join(f'`{p}`' for p in files)}. "
                              + " ".join(file_warnings))
        windows = day_windows([reward_day(t, cfg) for _, _, t in new], cfg)
        if len(windows) > 31:
            raise ReportError(f"The uploaded file has trades on {len(windows)} different days. Upload at most 31 "
                              "days at a time.")
    lines, paths = make_reports(cfg, windows, trades, now, args.link_base)
    if not (args.date_from or args.date_to or args.day):
        lines = [f"📤 New trades file{'s' if len(files) > 1 else ''}: {', '.join(f'`{p}`' for p in files)}", ""] + lines
    if warnings:
        lines += ["", "⚠️ **Trades files:**"] + [f"- {w}" for w in warnings]
    return lines, paths


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=CONFIG)
    p.add_argument("--day", action="append", help="Reward day YYYY-MM-DD (repeatable)")
    p.add_argument("--from", dest="date_from", help="Custom window start, e.g. '2026-10-07 00:00'")
    p.add_argument("--to", dest="date_to", help="Custom window end")
    p.add_argument("--before", help="After an upload: the commit before the push (report the new files' days)")
    p.add_argument("--after", help="After an upload: the pushed commit")
    p.add_argument("--link-base", default="", help="URL prefix for download links")
    p.add_argument("--summary-file", default=SUMMARY_FILE)
    a = p.parse_args()
    try:
        lines, paths = run(a)
        ok = True
    except ReportError as e:
        lines, paths, ok = ["❌ **Couldn't make the report**", "", str(e)], [], False
    if lines is None:
        print("No new trades file in this push; nothing to do.")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("skip=true\n")
        return
    with open(a.summary_file, "w") as f:
        f.write("\n".join(lines).strip() + "\n")
    print("\n".join(lines))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"reports={' '.join(paths)}\n")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
