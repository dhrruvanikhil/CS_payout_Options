# Plotline Quiz Rewards

Makes a daily reward file: who completed a Plotline quiz, how many answers they got right, when they finished,
and the reward for those who also traded the same day. Runs free on GitHub Actions; everything is done in the
browser. It's independent of the quiz segment sync repo and only reads from Plotline (it never changes anything there).

## Everyday use
1. Upload the day's trades CSV: open the `uploads` folder → **Add file → Upload files** → **Commit changes**.
   It needs the columns `user_id`, `email`, `trade_time`, comma- or tab-separated:
   ```
   user_id	email	trade_time
   23c461a1-0e4c-44c7-a513-243d7259b652	someone@example.com	2026-09-29T21:05:39+0530
   ```
   Times without a timezone (`2026-09-29 21:05:39`) are taken as IST.
2. Within a couple of minutes the pinned **🎁 Quiz rewards** issue gets a comment for each day in the file, with the
   totals and a link to `reports/rewards_<day>.csv`. Open it and click the download button (⬇) to save it.

To make (or remake) a report for any day or a custom time range, use **📄 Make a report** on the pinned issue.
It uses every trades file in `uploads/`, and the result is posted on the request. Reopen the request to make it again.

## Rules
- **Completed** = answered every question of a quiz in one attempt (right or wrong). The completion time is the
  attempt's last answer.
- **Correct answers** = the attempt's "Correct answer!" screens. Plotline's own `score` field is always 0 for these
  quizzes, so it isn't used.
- **Reward day** = 00:00:00 to 23:59:59 IST (⚙️ Settings can move the start, e.g. 06:00 to 05:59:59 next day).
  A user is rewarded when their completion and a trade fall in the same reward day. Examples:
  completed 23:50 on the 7th → the 7th's report (paid on the 8th); completed 00:15 on the 8th → the 8th's report
  (paid on the 9th).
- **Reward**: every answer correct → Rs. 50; any other score, including 0 → Rs. 25; no trade that day → 0 (still
  listed). Amounts are set in ⚙️ Settings.
- **One reward per user per day**, for their first completed quiz that day. **Testers** (👥) are left out.
- Plotline's export leaves out the newest 30 minutes, so make a day's report after 00:30 the next day (later is fine).
  A report made earlier says so.

The report columns: `reward_day, user_id, email, quiz, correct_answers, total_questions, completed_at,
traded_same_day, trade_time, reward`. `email` comes from the trades CSVs, so it's empty for users who didn't trade.
`trade_time` is their first trade in the window.

## Repo files
```
.github/workflows/rewards-report.yml   # makes reports: after an upload, from the 📄 form, or Actions → Run workflow
.github/workflows/rewards-admin.yml    # the forms: applies them, replies, keeps the pinned issue updated
.github/ISSUE_TEMPLATE/                # the 5 forms: add/remove quiz, testers, settings, make a report
rewards.py                             # the report script
admin.py                               # backend for the forms and the pinned issue
config.yaml                            # quizzes, reward amounts, day start, testers
test_rewards.py                        # offline tests: python -m unittest
uploads/                               # trades CSVs you upload
reports/                               # reward files, written automatically
```

## One-time setup (browser only)
1. **Make your own copy**: on this template repo click **Use this template → Create a new repository**, choose
   your own account as owner and **Private** (your reports will hold user IDs and emails). Then open its
   **Actions** tab and enable workflows if GitHub asks.
2. **Add the secret**: Settings → Secrets and variables → Actions → `PLOTLINE_API_SECRET` (the same Plotline API
   secret as the quiz sync repo; the export only needs the secret, not the key).
3. **Allow the bot to save**: Settings → Actions → General → Workflow permissions → **Read and write**. If `main` has
   branch protection, allow `github-actions[bot]` to push.
4. **Create the pinned issue**: Actions → **rewards-admin** → Run workflow.
5. **Add the quizzes** with ➕ on the pinned issue (Plotline campaign ID from the quiz's URL, number of questions),
   and your testers with 👥.

Only repository collaborators, members and owners can use the forms; anyone else is refused.

## Admin notes
- A report for a day uses trades from every file in `uploads/` (duplicates are ignored), so a day can be split
  across files. Uploading a file reports only the days that file has trades in. Remaking a report overwrites its file.
- If an attempt is missing a Correct/Incorrect screen (e.g. the app was closed on the last one), its correct count
  may be low; the report says how many.
- Plotline's quiz export: `GET /api/v2/export/quizzes`, 60 requests/min (retried on 429), 100k rows per page.
