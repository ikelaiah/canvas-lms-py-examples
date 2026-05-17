# Example — Fetch All Discussion Topics Across an Institution

Retrieves every Canvas discussion topic from every course in the account (including unpublished and concluded courses), and writes the merged result to JSON and CSV.

> ✅ **No masquerade required.** Unlike the [Conversations example](../conversations/README.md), this script only needs an admin token with **account read access** — there's no `as_user_id` involvement and no per-user audit trail.

---

## What this fetches

Canvas course **Discussions** are the threaded forum-style messages that live under a course's "Discussions" navigation item. They're a different feature from:

| You want…                          | This script?  | Use instead                                   |
| ---------------------------------- | ------------- | --------------------------------------------- |
| **Course Discussions**             | ✅ yes         | This script                                   |
| **Course Announcements**           | ⚠️ partial     | Announcements share the discussion_topics endpoint with a filter; this script returns them but doesn't separate them. Filter by `is_announcement` field in the output. |
| **Inbox / Conversations** messages | ❌ no          | [`src/conversations/`](../conversations/README.md) |
| **Chat tool** (per-course chat)    | ❌ no          | No public REST API (see [docs/SECURITY.md](../../docs/SECURITY.md) for the broader context) |

---

## How it works

### Algorithm

```text
1. List every course in the account (including unpublished + concluded):
      GET /api/v1/accounts/:account_id/courses
           ?state[]=available
           ?state[]=completed
           ?state[]=unpublished
           ?include[]=term
      Follow Link: rel="next" until exhausted.

2. For each course C in that list (in parallel):
      GET /api/v1/courses/:course_id/discussion_topics
           ?per_page=100
           ?include[]=all_dates
      Pulls every topic the course owns.

3. (Optional, --with-entries) For each topic T:
      GET /api/v1/courses/:course_id/discussion_topics/:topic_id/entries
           ?per_page=100
      Pulls the top-level entries. Sequential within a course; the
      course-level parallelism is usually enough.

4. Write the merged list to <output_dir>/discussions.{json,csv}.
```

### What this does NOT do

- It does **not** fetch nested entry replies (`/entries/:id/replies`). Top-level entries only, when `--with-entries` is passed. For a complete nested view, post-process the topic ids from the JSON.
- It does **not** separate Announcements from Discussions. Filter by the `is_announcement` field in the JSON if needed.
- It does **not** fetch attachments or media objects referenced from messages. The `message` field is HTML and may contain links to attachment endpoints.

---

## Setup

See the [top-level README](../../README.md) for shared setup (Python, `.env.prod`, getting a Canvas API token).

This script needs an admin token with **read access to the account and its courses**. No masquerade permission required.

---

## Running

```powershell
# default — discussion topics only (fast)
python src/courses/fetch_discussions.py

# also fetch top-level replies for each topic (much slower)
python src/courses/fetch_discussions.py --with-entries

# custom output folder
python src/courses/fetch_discussions.py -o exports\2026-05

# override the institution id
python src/courses/fetch_discussions.py -i 42
```

### Command-line flags

| Flag                        | Description                                                                  | Default   |
| --------------------------- | ---------------------------------------------------------------------------- | --------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                                  | `output/` |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod`              | —         |
| `-w`, `--workers N`         | Parallel workers for per-course fetches. Use `1` for serial.                 | `5`       |
| `--with-entries`            | Also fetch top-level entries for each topic (significantly more API calls)   | off       |
| `-v`, `--verbose`           | Enable debug logging                                                         | off       |
| `-h`, `--help`              | Show usage                                                                   | —         |

### Sample output

```text
10:14:02  INFO     Canvas base URL : https://example.instructure.com
10:14:02  INFO     Account / inst. : 1
10:14:02  INFO     Output JSON     : output\discussions.json
10:14:02  INFO     Output CSV      : output\discussions.csv
10:14:02  INFO     Parallel workers: 5
10:14:02  INFO     Fetch entries   : no
10:14:02  INFO     Listing courses in account 1 ...
10:14:03  INFO       page 1/4 — fetched 100 courses
10:14:04  INFO       page 2/4 — fetched 100 courses
...
10:14:07  INFO     Found 312 courses in account 1
10:14:08  INFO     [1/312] course 1024 (Year 7 English) — 14 topics
10:14:08  INFO     [2/312] course 1025 (Year 7 Maths) — 8 topics
...
10:16:41  INFO     Done in 154.3s
10:16:41  INFO     Courses processed : 311
10:16:41  INFO     Courses skipped   : 1
10:16:41  INFO     Total topics      : 2,841
```

---

## Output files

| File               | Format                                                  | Use it for                                                      |
| ------------------ | ------------------------------------------------------- | --------------------------------------------------------------- |
| `discussions.json` | Array of `{"course": {...}, "topics": [...]}` objects   | Full fidelity — every Canvas field, optionally including entries|
| `discussions.csv`  | One row per topic, flattened with course context inline | Open in Excel, filter by term/course, pivot                     |

### CSV columns

`course_id`, `course_name`, `course_workflow_state`, `term_name`, `topic_id`, `title`, `topic_type`, `discussion_type`, `published`, `posted_at`, `delayed_post_at`, `lock_at`, `last_reply_at`, `discussion_subentry_count`, `unread_count`, `read_state`, `pinned`, `locked`, `author_id`, `author_name`, `url`, `html_url`, `message_preview` (first 200 chars, HTML-stripped), `entries_fetched` (0 unless `--with-entries`).

> ℹ️ The full HTML `message` body is preserved in the JSON output. CSV only holds a 200-char preview for readability.

---

## Performance

For a typical school-sized institution (200–500 courses, ~10 topics each):

| Mode                       | Approx. wall time              |
| -------------------------- | ------------------------------ |
| Topics only, 5 workers     | 1–5 min                        |
| With entries, 5 workers    | 10–30 min (depends on activity)|

`--with-entries` makes one extra API call per topic, so a 500-course / 10-topics-each institution becomes 500 + 5,000 = 5,500 calls instead of 500.

The same rate-limit defenses as the [Conversations example](../conversations/README.md#rate-limiting-http-429) apply here — bounded retry with jittered backoff, global cooldown gate, atomic writes, partial-results-preserved Ctrl+C.

---

## Failure handling

| Scenario                       | Behavior                                                         | Exit code |
| ------------------------------ | ---------------------------------------------------------------- | --------- |
| Missing env vars               | Logs all missing names, fails before any HTTP call               | `2`       |
| `401`/`403` on Phase 1         | Logs hint about admin token requirements                         | `2`       |
| `404` on Phase 1               | Logs hint about wrong account id                                 | `2`       |
| `401`/`403`/timeout per course | That course skipped, run continues                               | `0`       |
| Entries fetch fails for topic  | That topic's `entries` is set to `[]`; other topics continue     | `0`       |
| Empty course list              | Warned, nothing to write                                         | `0`       |
| Write error                    | Temp files cleaned up                                            | `3`       |
| **Ctrl+C**                     | Pending workers cancelled; **partial results are still written** | `130`     |
| Unexpected exception           | Full traceback logged at ERROR level                             | `1`       |

---

## Notes & limitations

- **Unpublished and concluded courses are included** by default. If you only want active courses, edit `list_account_courses()` to drop the extra `state[]` values.
- **Announcements come back too.** They share the `discussion_topics` endpoint. Filter by `is_announcement` in the JSON or add a column to the CSV.
- **Entry replies (nested) are not fetched.** Only top-level entries when `--with-entries` is passed.
- **Output is written once, at the end** (or on Ctrl+C). Atomic temp-file + rename means a previous good output is never replaced with a half-written file.

---

## Troubleshooting

| Symptom                                  | Likely cause                                                                  |
| ---------------------------------------- | ----------------------------------------------------------------------------- |
| `401 Unauthorized` immediately           | Token is wrong, expired, or revoked                                           |
| `404` on account listing                 | `CANVAS_ACCOUNT_ID` is wrong, or token user has no admin role on that account |
| Some courses skipped with `403`          | Admin role is scoped to a sub-account; some courses live elsewhere in the hierarchy |
| `429` repeatedly                         | Rate limited — the script will retry, but consider running off-peak           |
| Empty `topics` arrays for many courses   | Discussions are disabled or simply unused for those courses; not an error     |
