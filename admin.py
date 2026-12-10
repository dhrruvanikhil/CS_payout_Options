#!/usr/bin/env python3
"""
No-code admin for the reward reports: applies the issue forms (.github/ISSUE_TEMPLATE) to config.yaml,
replies on the issue, and keeps the pinned "Quiz rewards" issue up to date (setup + every report).

  python admin.py parse          # which form is this issue? (workflow output `kind`, plus report inputs)
  python admin.py apply          # apply a config form to config.yaml, write reply.md + commit_msg.txt
  python admin.py respond --issue N [--commit SHA] [--close] [--failed --run-url URL]
  python admin.py post-report [--issue N] [--run-url URL]   # post reply.md (0 = the pinned issue)
  python admin.py dashboard      # refresh the pinned issue
"""
import argparse
import datetime as dt
import os
import re
import sys

import requests
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

import rewards

CONFIG = rewards.CONFIG
REPLY_FILE = rewards.SUMMARY_FILE
COMMIT_MSG_FILE = "commit_msg.txt"
DASHBOARD_LABEL = "rewards-dashboard"
ALLOWED_AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}  # people with access to the repo

ACTION_FIELD = "What do you want to do?"
KINDS = {
    "Add a quiz": "add_quiz",
    "Remove a quiz": "remove_quiz",
    "Change testers": "testers",
    "Change settings": "settings",
    "Make a report": "report",
}
TEMPLATES = {
    "add_quiz": ("01-add-quiz.yml", "➕ Add a quiz"),
    "remove_quiz": ("02-remove-quiz.yml", "🗑️ Remove a quiz"),
    "testers": ("03-testers.yml", "👥 Testers"),
    "settings": ("04-settings.yml", "⚙️ Settings"),
    "report": ("05-report.yml", "📄 Make a report"),
}
CONFIG_KINDS = {"add_quiz", "remove_quiz", "testers", "settings"}
KEEP = "Keep as it is"
TRADE_ORDER = {"Any time in the same day": False, "Only after the quiz was completed": True}
OPT_CONFIRM_REMOVE = "Yes, remove this quiz"


class UserError(Exception):
    """A problem with what the user typed; shown to them as-is."""


class NoChange(Exception):
    """The request only repeats what's already set."""


# ----------------------------------------------------------------- issue form parsing
def parse_form(body):
    """Issue forms arrive as '### Label' headings each followed by the answer."""
    fields, cur = {}, None
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        if line.startswith("### "):
            cur = line[4:].strip()
            fields[cur] = []
        elif cur is not None:
            fields[cur].append(line)
    out = {}
    for k, v in fields.items():
        text = "\n".join(v).strip()
        out[k] = "" if text == "_No response_" else text
    return out


def request_kind(form):
    return KINDS.get(form.get(ACTION_FIELD, ""), "")


def checked(form, label, option):
    return bool(re.search(r"^- \[[xX]\] " + re.escape(option) + r"\s*$", form.get(label, ""), re.M))


def parse_date(value, label):
    v = value.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return dt.datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    raise UserError(f"**{label}**: couldn't read `{v}` as a date. Use a format like `2026-10-07` or `07/10/2026`.")


def parse_int(value, label, minimum=0):
    v = value.strip().replace(",", "")
    if not re.fullmatch(r"\d+", v) or int(v) < minimum:
        raise UserError(f"**{label}**: `{value.strip()}` should be a whole number (at least {minimum}).")
    return int(v)


def parse_campaign_id(value, label, warnings):
    v = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", v):
        raise UserError(f"**{label}**: `{v}` doesn't look like a campaign ID. Copy it from the campaign's URL in Plotline.")
    if not re.fullmatch(r"[0-9a-f]{24}", v):
        warnings.append(f"Campaign ID `{v}` doesn't look like the usual 24-character Plotline ID. Double-check it.")
    return v


def split_user_ids(value, label):
    users = [u for u in re.split(r"[\s,;]+", value) if u]
    bad = [u for u in users if not re.fullmatch(r"[A-Za-z0-9_.@:+-]+", u)]
    if bad:
        raise UserError(f"**{label}**: these don't look like user IDs: {', '.join(bad)}")
    return users


def pick_quiz(quizzes, value):
    """A quiz by its number, name or Plotline campaign ID."""
    v = value.strip()
    for i, q in enumerate(quizzes):
        if v in (str(i + 1), str(q.get("campaign_id"))) or v.casefold() == str(q.get("name", "")).casefold():
            return i
    listed = ", ".join(f"{i + 1} ({q.get('name')})" for i, q in enumerate(quizzes)) or "none yet"
    raise UserError(f"**Quiz**: `{v}` isn't one of the quizzes: {listed}.")


# ----------------------------------------------------------------- config file
def _yaml():
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    y.width = 4096
    return y


def read_config(path):
    with open(path) as f:
        return _yaml().load(f)


def write_config(path, cfg):
    with open(path, "w") as f:
        _yaml().dump(cfg, f)


def Q(s):
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString
    return DoubleQuotedScalarString(s)


def flow(d):
    m = CommentedMap(d)
    m.fa.set_flow_style()
    return m


# ----------------------------------------------------------------- appliers
def apply_add(root, form, done, warnings):
    if root.get("quizzes") is None:
        root["quizzes"] = []
    quizzes = root["quizzes"]
    name = form.get("Quiz name", "").strip()
    if not name:
        raise UserError("**Quiz name** is empty.")
    cid = parse_campaign_id(form.get("Plotline campaign ID", ""), "Plotline campaign ID", warnings)
    for i, q in enumerate(quizzes):
        if str(q.get("campaign_id")) == cid:
            raise UserError(f"**Plotline campaign ID**: `{cid}` is already quiz {i + 1} ({q.get('name')}).")
    n = parse_int(form.get("Number of questions", ""), "Number of questions", minimum=1)
    quizzes.append(flow({"name": Q(name), "campaign_id": Q(cid), "questions": n}))
    done.append(f"Added **{name}** (Plotline campaign `{cid}`, {n} questions) as quiz {len(quizzes)}")
    return f"add quiz '{name}'"


def apply_remove(root, form, done, warnings):
    quizzes = root.get("quizzes") or []
    if not checked(form, "Confirm", OPT_CONFIRM_REMOVE):
        raise UserError("Please tick the **Confirm** box to remove a quiz.")
    i = pick_quiz(quizzes, form.get("Quiz", ""))
    q = quizzes.pop(i)
    done.append(f"Removed **{q.get('name')}** (`{q.get('campaign_id')}`). Reports made before keep it.")
    return f"remove quiz '{q.get('name')}'"


def apply_testers(root, form, done, warnings):
    if root.get("testers") is None:
        root["testers"] = []
    testers = root["testers"]
    have = [str(t) for t in testers]
    add = split_user_ids(form.get("Add these user IDs", ""), "Add these user IDs")
    remove = split_user_ids(form.get("Remove these user IDs", ""), "Remove these user IDs")
    if not add and not remove:
        raise UserError("Both fields are empty: enter user IDs to add or remove.")
    for u in add:
        if u not in have:
            testers.append(Q(u))
            have.append(u)
            done.append(f"Added tester `{u}`")
    for u in remove:
        if u in have:
            del testers[have.index(u)]
            have.remove(u)
            done.append(f"Removed tester `{u}`")
        else:
            warnings.append(f"`{u}` wasn't a tester.")
    return f"testers +{len(add)} -{len(remove)}"


def apply_settings(root, form, done, warnings):
    rw = root.setdefault("rewards", CommentedMap())
    if v := form.get("Reward when all answers are correct (Rs.)", "").strip():
        rw["full_score"] = parse_int(v, "Reward when all answers are correct (Rs.)")
        done.append(f"Reward for all answers correct: **{rewards.rupees(rw['full_score'])}**")
    if v := form.get("Reward otherwise (Rs.)", "").strip():
        rw["other_score"] = parse_int(v, "Reward otherwise (Rs.)")
        done.append(f"Reward otherwise: **{rewards.rupees(rw['other_score'])}**")
    if v := form.get("Reward day starts at", "").strip():
        try:
            t = rewards.parse_clock(v, "Reward day starts at")
        except rewards.ReportError:
            raise UserError(f"**Reward day starts at**: `{v}` should be a time like `00:00` (24-hour clock).")
        root["day_start"] = Q(f"{t:%H:%M}")
        done.append(f"A reward day now runs from **{t:%H:%M}** to {t:%H:%M} the next day")
    v = form.get("Which trades count?", "")
    if v and v != KEEP:
        if v not in TRADE_ORDER:
            raise UserError(f"**Which trades count?**: `{v}` is not one of the choices.")
        root["trade_after_quiz"] = TRADE_ORDER[v]
        done.append(f"Trades that count: **{v.lower()}**")
    if not done:
        raise UserError("Nothing to change: every field was left blank.")
    return "settings"


APPLIERS = {"add_quiz": apply_add, "remove_quiz": apply_remove, "testers": apply_testers,
            "settings": apply_settings}


def apply_request(body, path=CONFIG):
    """Apply a config form. Returns (reply text, one-line summary)."""
    form = parse_form(body)
    kind = request_kind(form)
    if kind not in APPLIERS:
        raise UserError("This isn't a settings request.")
    with open(path) as f:
        original = f.read()
    root = read_config(path)
    done, warnings = [], []
    summary = APPLIERS[kind](root, form, done, warnings)
    write_config(path, root)
    with open(path) as f:
        if f.read() == original:
            raise NoChange(f"Everything in this request is already set ({summary}).")
    try:
        rewards.load_config(path)  # the same check the reports use
    except (rewards.ReportError, Exception) as e:
        with open(path, "w") as f:
            f.write(original)
        raise UserError(f"The change would make the setup invalid: {e}")
    lines = [f"✅ **Done, the change is saved** ({summary}).", ""] + [f"- {d}" for d in done]
    if warnings:
        lines += ["", "⚠️ **Please check:**"] + [f"- {w}" for w in warnings]
    lines += ["", "It applies to every report made from now on. Reports already made aren't changed; make one "
                  f"again with [{TEMPLATES['report'][1]}]({form_url('report')}) if needed."]
    return "\n".join(lines), summary


def report_inputs(form):
    """(day, from, to) from the report form, as strings for rewards.py."""
    day = form.get("Reward day", "").strip()
    frm, to = form.get("From", "").strip(), form.get("To", "").strip()
    if frm or to:
        if not (frm and to):
            raise UserError("For a custom window fill in both **From** and **To** (or neither, and use **Reward day**).")
        return "", frm, to
    if not day:
        raise UserError("Fill in **Reward day**, or **From** and **To**.")
    return parse_date(day, "Reward day").isoformat(), "", ""


# ----------------------------------------------------------------- GitHub API
def repo_url():
    return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ.get('GITHUB_REPOSITORY', '')}"


def form_url(kind):
    return f"{repo_url()}/issues/new?template={TEMPLATES[kind][0]}"


def gh(method, path, allow=(), **kw):
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    url = path if path.startswith("https://") else f"{api}/repos/{os.environ['GITHUB_REPOSITORY']}{path}"
    r = requests.request(method, url, timeout=30, headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json"}, **kw)
    if r.status_code >= 400 and r.status_code not in allow:
        sys.exit(f"GitHub API {method} {path} -> {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else {}


def comment(issue, text):
    gh("POST", f"/issues/{issue}/comments", json={"body": text})


def close(issue):
    gh("PATCH", f"/issues/{issue}", json={"state": "closed", "state_reason": "completed"})


# ----------------------------------------------------------------- dashboard
def render_dashboard(cfg):
    rw = cfg["rewards"]
    day = f"{cfg['_day_start']:%H:%M}"
    lines = [
        "# 🎁 Quiz rewards", "",
        "**To get a day's reward file:** upload that day's trades CSV "
        f"([upload here]({repo_url()}/upload/main/{rewards.UPLOADS})). The report appears below as a comment "
        f"within a couple of minutes. To make one for any date or time range, use "
        f"[{TEMPLATES['report'][1]}]({form_url('report')}).", "",
        "The CSV needs the columns `user_id`, `email` and `trade_time` (e.g. `2026-09-29T21:05:39+0530`).", "",
        "## Rules", "",
        f"- A reward day runs from **{day}** to **{day}** the next day ({cfg['_tz'].key}).",
        "- A user is rewarded when they **complete a quiz** (answer every question in one attempt) and **trade** "
        + ("**after completing it**, within the same reward day." if cfg["trade_after_quiz"]
           else "within the same reward day, in any order."),
        f"- All answers correct: **{rewards.rupees(rw['full_score'])}**. Otherwise (including 0 correct): "
        f"**{rewards.rupees(rw['other_score'])}**.",
        "- One reward per user per day, for their first completed quiz that day. Testers are left out.", "",
        "## Quizzes", "",
    ]
    if cfg["quizzes"]:
        lines += ["| # | Quiz | Plotline campaign ID | Questions |", "|---|---|---|---|"]
        lines += [f"| {i + 1} | {q['name']} | `{q['campaign_id']}` | {q['questions']} |"
                  for i, q in enumerate(cfg["quizzes"])]
    else:
        lines += [f"_No quizzes yet. Add them with [{TEMPLATES['add_quiz'][1]}]({form_url('add_quiz')})._"]
    lines += ["", f"**Testers:** {len(cfg['testers'])}" + (
        f" ({', '.join(f'`{t}`' for t in cfg['testers'])})" if cfg["testers"] else ""), "",
        "## Change something", "",
        " · ".join(f"[{TEMPLATES[k][1]}]({form_url(k)})" for k in TEMPLATES), "",
        "<sub>This issue is updated automatically. Don't edit it; use the links above.</sub>"]
    return "\n".join(lines)


def dashboard_issue(create=True):
    found = gh("GET", "/issues", params={"labels": DASHBOARD_LABEL, "state": "open", "per_page": 1})
    if found or not create:
        return found[0] if found else None
    gh("POST", "/labels", allow=(422,), json={
        "name": DASHBOARD_LABEL, "color": "0e8a16", "description": "The auto-updated rewards issue"})
    new = gh("POST", "/issues", json={"title": "🎁 Quiz rewards", "body": "…", "labels": [DASHBOARD_LABEL]})
    # Pinning is a nice-to-have; ignore if the token isn't allowed to.
    graphql = os.environ.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql")
    requests.post(graphql, timeout=30, headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"},
                  json={"query": "mutation($id:ID!){pinIssue(input:{issueId:$id}){issue{number}}}",
                        "variables": {"id": new["node_id"]}})
    return new


def upsert_dashboard():
    issue = dashboard_issue()
    gh("PATCH", f"/issues/{issue['number']}", json={"body": render_dashboard(rewards.load_config(CONFIG))})
    return issue


# ----------------------------------------------------------------- commands
def out(**kv):
    for k, v in kv.items():
        print(f"{k}={v}")


def cmd_parse(_):
    issue = os.environ["ISSUE"]
    form = parse_form(os.environ.get("BODY", ""))
    kind = request_kind(form)
    if not kind:
        return out(kind="none")  # the dashboard or a normal issue
    if os.environ.get("ASSOC") not in ALLOWED_AUTHORS:
        comment(issue, "🚫 Only people with access to this repository can make changes or reports.")
        close(issue)
        return out(kind="denied")
    if kind in CONFIG_KINDS:
        return out(kind=kind)
    try:
        day, frm, to = report_inputs(form)
    except UserError as e:
        comment(issue, f"⚠️ **Couldn't start the report**\n\n- {e}\n\n"
                       "Fix it by editing this issue (**···** → **Edit**) and saving; it will run automatically.")
        return out(kind="invalid")
    run_url = f"{repo_url()}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    comment(issue, f"⏳ **Making the report.** It usually takes a minute or two; it will be posted here. "
                   f"([watch it run]({run_url}))")
    out(kind=kind, day=day, date_from=frm, date_to=to)


def cmd_apply(_):
    try:
        reply, summary = apply_request(os.environ.get("BODY", ""))
    except UserError as e:
        with open(REPLY_FILE, "w") as f:
            f.write(f"⚠️ **Couldn't make this change**\n\n- {e}\n\n"
                    "Nothing was changed. Fix it by editing this issue (**···** → **Edit**) and saving; "
                    "it will be tried again automatically.")
        return out(status="error")
    except NoChange as e:
        with open(REPLY_FILE, "w") as f:
            f.write(f"✅ **Nothing to change.** {e}")
        return out(status="unchanged")
    with open(REPLY_FILE, "w") as f:
        f.write(reply)
    with open(COMMIT_MSG_FILE, "w") as f:
        f.write(f"Config: {summary}\n\nRequested in #{os.environ.get('ISSUE')} "
                f"by @{os.environ.get('AUTHOR', 'unknown')}\n")
    out(status="ok")


def cmd_respond(a):
    if a.failed:
        text = ("❌ **Something went wrong while saving the change**, so it was not applied. "
                f"Share this link with an admin: {a.run_url}")
    else:
        with open(REPLY_FILE) as f:
            text = f.read()
        if a.commit:
            text += f"\n\n<sub>[See exactly what changed]({repo_url()}/commit/{a.commit})</sub>"
    comment(a.issue, text)
    if a.close:
        close(a.issue)


def cmd_post_report(a):
    """Post the report summary on the request issue, or on the pinned issue for uploads."""
    if os.path.exists(REPLY_FILE):
        with open(REPLY_FILE) as f:
            text = f.read().strip()
    else:
        text = "❌ **Couldn't make the report.** Something went wrong before it started."
    if a.saved == "failed":
        text = ("❌ **The report was made but couldn't be saved to the repository.** Share the log link with "
                "an admin.\n\n" + text)
    if a.run_url:
        text += f"\n\n<sub>[Log]({a.run_url})</sub>"
    issue = a.issue or dashboard_issue()["number"]
    comment(issue, text)
    if a.issue and a.close:
        close(a.issue)


def cmd_dashboard(_):
    upsert_dashboard()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("parse").set_defaults(fn=cmd_parse)
    sub.add_parser("apply").set_defaults(fn=cmd_apply)
    r = sub.add_parser("respond")
    r.add_argument("--issue", required=True)
    r.add_argument("--commit")
    r.add_argument("--close", action="store_true")
    r.add_argument("--failed", action="store_true")
    r.add_argument("--run-url", default="")
    r.set_defaults(fn=cmd_respond)
    pr = sub.add_parser("post-report")
    pr.add_argument("--issue", type=int, default=0)
    pr.add_argument("--close", action="store_true")
    pr.add_argument("--saved", default="")
    pr.add_argument("--run-url", default="")
    pr.set_defaults(fn=cmd_post_report)
    sub.add_parser("dashboard").set_defaults(fn=cmd_dashboard)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
