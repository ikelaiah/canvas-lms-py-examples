# Example — Fetch All Inbox Conversations Across an Institution

Retrieves every Canvas **Inbox** conversation visible to every user in the institution, and writes the merged result to JSON and CSV.

> ⚠️ **Read [Before you run this](#before-you-run-this) FIRST.** This script uses Canvas's masquerade feature, which has real audit/legal/political implications. There are simpler alternatives you should consider first.

## ❗ This is NOT the Canvas Chat tool

Canvas has multiple messaging surfaces, and they live in completely separate parts of the data model. **This script only handles the Inbox** (the envelope icon in the global nav). If you came here looking for something else, redirect now:

| You want history from…                      | This script?       | Where to actually look                                                                                              |
| ------------------------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------- |
| **Inbox / Conversations** (envelope icon)   | ✅ **yes, run it** | `/api/v1/conversations` — what this script wraps                                                                    |
| **Chat tool** (per-course "Chat" nav item)  | ❌ no              | **No public REST API.** Use Canvas Data 2 (DAP) if available, or check if Chat is even enabled at your institution. |
| **Discussions / Announcements**             | ❌ no              | `/api/v1/courses/:id/discussion_topics`                                                                             |
| **Assignment / submission comments**        | ❌ no              | `/api/v1/courses/:id/assignments/:id/submissions/:id`                                                               |
| **Third-party chat via LTI** (Teams, Slack) | ❌ no              | That vendor's API — Canvas doesn't store the messages                                                               |

> 💡 Quick sanity check: log into Canvas as the user, click the **envelope icon** in the global nav. Those threads — and only those — are what this script retrieves.

---

## Before you run this

Canvas's REST API has **no "list all conversations in an account" endpoint**. The Conversations endpoints are all per-user (your inbox, your sent items, your archived). To collect conversations institution-wide via the REST API, the only mechanism is **masquerade** — an admin token making API calls "as" each user in turn (`?as_user_id=<id>`).

That works, but you should think about whether you should do it, and whether there's an easier path.

### Quick smoke test — do this first (30 seconds)

Before doing anything else, verify masquerade actually works on your Canvas instance with your token. Pick any user id you can see in the admin UI (your own works fine) and run:

```powershell
# PowerShell
$token  = ((Get-Content .env.prod | Select-String "CANVAS_ADMIN_API_TOKEN") -split "=", 2)[1]
$baseUrl= ((Get-Content .env.prod | Select-String "CANVAS_BASE_URL") -split "=", 2)[1]
$userId = 1   # <- replace with a real user id

curl -H "Authorization: Bearer $token" "$baseUrl/api/v1/conversations?as_user_id=$userId&per_page=5"
```

| Response                        | Meaning                                                                                      |
| ------------------------------- | -------------------------------------------------------------------------------------------- |
| JSON array (even an empty `[]`) | ✅ Masquerade works. The script will work.                                                   |
| `401` / `unauthenticated`       | Token is wrong, expired, or revoked.                                                         |
| `401`/`403` with valid token    | Token's user lacks **"Users - act as"** permission. Need IT to enable it on your admin role. |
| `404`                           | User id doesn't exist — pick a different one.                                                |

**If the smoke test passes, you're good to go** — proceed to [Setup](#setup). If it fails for any reason other than a typo, see "Path B" below before troubleshooting further.

### Path A — Canvas Data 2 (DAP)

If your institution subscribes to **[Canvas Data 2 (DAP)](https://portal.inshosteddata.com/)** — most paid institutions do — you have a Postgres replica of the entire Canvas database, updated nightly, including the `conversations`, `conversation_messages`, and `conversation_participants` tables.

| Property              | Canvas Data 2          | This script                       |
| --------------------- | ---------------------- | --------------------------------- |
| Speed                 | Seconds (SQL query)    | 10–60 minutes (10,000 API calls)  |
| Freshness             | ~24 hours stale        | Real-time                         |
| Masquerade audit hits | **None**               | One per user                      |
| Required permissions  | DAP credentials        | Admin + "Users - act as"          |
| Legal/HR friction     | Low (normal analytics) | Higher (per-user inbox access)    |

**Ask your Canvas admin or IT:** *"Do we have Canvas Data 2? How do I get access?"* If yes — **stop reading this README** and write a SQL query instead. Use this script only as a reference for the API patterns.

### Path B — Masquerade (what this script does)

If Canvas Data 2 isn't available, masquerade is the **only practical option** for institution-scale conversation extraction via the REST API.

Things you need to understand before running it:

1. **Every masquerade call is audited.** Canvas logs `admin X read user Y's data at time Z` in the admin masquerade log, visible to other admins. For a 10,000-user run, expect 10,000+ entries in that log.
2. **The token's user needs the "Users - act as" permission.** A regular admin role does not include this by default — your IT/Canvas team must enable it on the role.
3. **You're reading staff and student inboxes wholesale.** Even with full permission, this may require coordination with HR, Legal, your DPO, and your records-management policy (FERPA in the US, GDPR in the EU, equivalent laws elsewhere).
4. **Verify with a smoke test first.** Before unleashing this on 10,000 users, run one call manually to confirm masquerade works on this endpoint at your institution:

   ```bash
   curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
     "https://your-institution.instructure.com/api/v1/conversations?as_user_id=USER_ID&per_page=5"
   ```

   If you get back a JSON array of conversations → ✅ proceed. If `401`/`403` → masquerade is blocked at your institution and this script will not work as-is.

### Path C — Don't do this institution-wide

If the underlying need is narrower than "every conversation ever":

- **Investigating a specific incident?** Use Canvas's [audit logs](https://developerdocs.instructure.com/services/canvas/resources/authentications_log) and Admin UI's masquerade-and-view feature for the few users involved.
- **Letting users export their own messages?** Canvas's UI has per-user export — no admin script needed.
- **Auditing recent activity?** Canvas Data 2's `conversation_messages` table filtered by `created_at` is far cheaper than a full export.

A focused, smaller-scope tool is almost always the right answer over a wholesale dump.

---

## How it works

**Goal:** collect every conversation belonging to every user in the institution — *including* users no longer enrolled in any course (alumni, withdrawn students, former staff, deactivated accounts).

### Why not walk courses → enrolments → users?

That traversal would miss anyone who isn't currently enrolled. We walk the **account user list** instead, because it contains every user the account knows about regardless of enrolment status.

### Why masquerade?

The Canvas API has no "list all conversations in an account" endpoint. [`GET /api/v1/conversations`](https://developerdocs.instructure.com/services/canvas/resources/conversations) is per-user and returns the *authenticated* user's inbox. To get someone else's inbox, an admin token must pass `as_user_id=<id>` — a Canvas-wide [masquerading](https://developerdocs.instructure.com/services/canvas/basics/file.developers#masquerading) parameter (documented in Canvas's API basics page, not on the Conversations endpoint reference).

### Algorithm

```text
1. List every user in the account (including deleted/inactive):
      GET /api/v1/accounts/:account_id/users
           ?include[]=deleted_users
           ?include[]=last_login
      Follow Link: rel="next" until exhausted.

2. For each user U in that list (in parallel):
      GET /api/v1/conversations
           ?as_user_id=U.id    ← masquerade as U
           ?scope=             ← all of U's conversations
           ?per_page=100
      Pulls U's entire inbox (sent + received + archived).

3. Deduplicate across users by conversation.id. A single conversation
   between A and B appears in both inboxes — we keep one copy.

4. Write the merged list to <output_dir>/conversations.{json,csv}.
```

### What this does NOT do

- It does **not** walk courses or enrolments. Course membership is irrelevant to which users are queried.
- It does **not** fetch full message bodies — only what the conversations *list* endpoint returns (which includes a 100-char `last_message` preview). Full thread bodies require a separate `GET /api/v1/conversations/:id` per conversation.
- It does **not** filter by date range, course, or scope. Everything visible to each user comes back.

---

## Setup

See the [top-level README](../../README.md) for shared setup (Python, `.env.prod`, getting a Canvas API token).

This script needs an admin token with the **"Users - act as"** (masquerade) permission, in addition to read access to the account.

---

## Running

```powershell
python src/conversations/fetch_conversations.py
```

### Command-line flags

| Flag                        | Description                                                     | Default   |
| --------------------------- | --------------------------------------------------------------- | --------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                     | `output/` |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod` | —         |
| `-w`, `--workers N`         | Parallel workers for per-user fetches. Use `1` for serial.      | `5`       |
| `-v`, `--verbose`           | Enable debug logging                                            | off       |
| `-h`, `--help`              | Show usage                                                      | —         |

Examples:

```powershell
# default — writes output/conversations.json and output/conversations.csv
python src/conversations/fetch_conversations.py

# custom output folder
python src/conversations/fetch_conversations.py -o exports\2026-05

# override the institution id without editing .env.prod
python src/conversations/fetch_conversations.py -i 42
```

### Sample output

```text
14:02:11  INFO     Canvas base URL : https://example.instructure.com
14:02:11  INFO     Account / inst. : 1
14:02:11  INFO     Output JSON     : output\conversations.json
14:02:11  INFO     Output CSV      : output\conversations.csv
14:02:11  INFO     Parallel workers: 5
14:02:11  INFO     Listing users in account 1 ...
14:02:12  INFO       page 1/13 — fetched 100 users
...
14:02:20  INFO     Found 1247 users in account 1
14:02:21  INFO     [1/1247] user 42 (Alice Smith) — +18 new (user total: 18, running unique: 18)
14:02:22  WARNING  HTTP 429 on https://... — retry in 4.0s [attempt 1/6]
14:02:26  INFO     [3/1247] user 43 (Bob Jones) — +10 new (user total: 12, running unique: 32)
...
14:08:54  INFO     Done in 403.1s
14:08:54  INFO     Users processed : 1244
14:08:54  INFO     Users skipped   : 3
14:08:54  INFO     Unique convos   : 8431
```

> ℹ️ With multiple workers, `[N/total]` lines arrive in *completion* order, not user-list order. Fast users finish before slow ones — that's expected.

---

## Output files

| File                 | Format                                                 | Use it for                                                                   |
| -------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------------- |
| `conversations.json` | JSON array of full Canvas conversation objects         | Programmatic access, full fidelity (nested participants, audience ids, etc.) |
| `conversations.csv`  | Flattened one-row-per-conversation CSV, UTF-8 with BOM | Open in Excel, pivot tables, quick scanning                                  |

The CSV columns are: `id`, `subject`, `workflow_state`, `last_message_at`, `last_authored_message_at`, `message_count`, `subscribed`, `private`, `starred`, `context_type`, `context_name`, `participant_count`, `participant_ids` (pipe-joined), `participant_names` (pipe-joined), `last_message`.

> ⚠️ `participant_count` reflects the *visible* participants in the Canvas list endpoint, which is truncated for very large threads. For the authoritative count, call `GET /api/v1/conversations/:id` per conversation.
>
> ℹ️ List columns use `|` as the within-cell separator (not `;` or `,`), to avoid corruption when names contain those characters (e.g. "Smith, Jr.").

See the [Canvas Conversations API docs](https://developerdocs.instructure.com/services/canvas/resources/conversations) for the full JSON schema.

---

## Performance & concurrency

For a typical institution (5,000–10,000 users), expect roughly:

| Users  | Workers    | Approx. wall time |
| ------ | ---------- | ----------------- |
| 5,000  | 1 (serial) | 20–40 min         |
| 5,000  | 5          | 5–10 min          |
| 10,000 | 1 (serial) | 40–80 min         |
| 10,000 | 5          | 10–20 min         |
| 10,000 | 10         | 8–15 min          |

Phase 2 (per-user conversation fetches) runs in a `ThreadPoolExecutor` with `-w` workers (default 5). Phase 1 (account user listing) stays serial — it's already fast and pagination must be sequential.

### Why not more workers?

Canvas rate-limits **per token**, not per connection — so 20 threads don't get you 20× throughput; they just hit the throttle 20× faster. The script's bounded retry/backoff keeps it stable, but above ~10 workers you'll spend more time backing off than fetching. Stay between **5 and 10** for best results.

If you're seeing many `429` warnings in the log, *lower* `-w`, don't raise it.

---

## Rate limiting (HTTP 429)

Three independent layers of defense — see [docs/SECURITY.md](../../docs/SECURITY.md) for the full walkthrough. Short version:

1. **Per-request retry** — up to 6 attempts, `Retry-After`-aware, capped at 60s per wait.
2. **Jittered backoff** — adds ±25% randomness so parallel workers don't re-synchronize.
3. **Global cooldown gate** — when 3+ workers hit 429 within 10s, *all* workers pause for 30s.

If a user still fails after all retries, that user is **skipped** and logged — the run continues. Skipped user ids are summarized at the end.

---

## Failure handling

| Scenario                     | Behavior                                                         | Exit code |
| ---------------------------- | ---------------------------------------------------------------- | --------- |
| Missing env vars             | Logs all missing names, fails before any HTTP call               | `2`       |
| `401`/`403` on Phase 1       | Logs hint about admin token requirements                         | `2`       |
| `404` on Phase 1             | Logs hint about wrong account id                                 | `2`       |
| Network error on Phase 1     | Logged                                                           | `2`       |
| `401`/`403`/timeout per user | That user skipped, run continues                                 | `0`       |
| Empty user list              | Warned, nothing to write                                         | `0`       |
| Write error                  | Temp files cleaned up                                            | `3`       |
| **Ctrl+C**                   | Pending workers cancelled; **partial results are still written** | `130`     |
| Unexpected exception         | Full traceback logged at ERROR level                             | `1`       |

---

## Notes & limitations

- **Runtime scales with user count.** A large institution will take a while; the script backs off automatically on 429.
- **Conversation bodies are not fetched.** The list endpoint returns a summary including a 100-char `last_message` preview. Full thread bodies require `GET /api/v1/conversations/:id` per conversation.
- **Masquerade is audited.** See "Before you run this" above.
- **Permanently deleted conversations are not recoverable.** The endpoint returns whatever each user can currently see.
- **Output is written once, at the end** (or on Ctrl+C). Long runs that crash unexpectedly between fetches and write lose collected data. The write itself is atomic.

---

## Troubleshooting

| Symptom                                                  | Likely cause                                                                  |
| -------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `401 Unauthorized` immediately                           | Token is wrong, expired, or revoked                                           |
| `401`/`403` on per-user calls but account listing works  | Token's user lacks **"Users - act as"** permission                            |
| `404` on account listing                                 | `CANVAS_ACCOUNT_ID` is wrong, or token user has no admin role on that account |
| `429` repeatedly                                         | Rate limited — the script will retry, but consider running off-peak           |
| Empty `participants` arrays                              | Canvas truncates `participants` for large threads (>~100 people)              |
