# Security & Defensive-Coding Features

This document highlights the security and reliability features built into the example script. The goal is to give readers a checklist they can adopt in their own Canvas API tooling — the same patterns apply to any production-grade API client.

> **Scope:** this is a *learning resource*, not a security audit. The script is designed for institution admins running it themselves against their own Canvas instance with their own token. It is NOT hardened for multi-tenant or hostile environments.

---

## 1. Secrets are never logged

The single biggest leak risk in any API client is accidentally printing the bearer token to logs, stdout, or error traces.

### How we prevent it

- **The log format is `%(asctime)s %(levelname)-7s %(message)s` — message only.** We never log headers, request objects, or session state. See [src/fetch_conversations.py — `setup_logging`](../src/fetch_conversations.py).
- **The bearer token lives in the `Authorization` header, never in the URL query string.** Headers are not part of `Response.url`, so URLs that *do* appear in retry warnings (`HTTP 429 on https://...`) cannot expose it.
- **An inline `SECURITY NOTE` comment in `setup_logging`** warns future maintainers:

  ```python
  # SECURITY NOTE: we deliberately format only the message — never the
  # request headers — so the bearer token cannot leak into stdout. If you
  # add new log statements, do NOT log `session.headers` or full request
  # objects.
  ```

### What you should adopt

- Never log full request objects (`requests.PreparedRequest`, `aiohttp.ClientRequest`, etc.) — they include headers.
- Never log `Session.headers` or `Session.auth`.
- Never log raw response objects in DEBUG without redaction — many libraries print headers in their repr.
- If you must debug an HTTP call, log `resp.status_code`, `resp.url`, and a digest of the body — not the response object itself.

---

## 2. Secrets live in a gitignored env file

Configuration is loaded from `.env.prod` via `python-dotenv`. The repo ships only `.env.prod.example` (a template with placeholders), and `.gitignore` blocks every `.env*` file except `.env.*.example`.

### How we prevent it

```gitignore
.env
.env.*
!.env.*.example
```

The `!` re-include rule is what lets us ship the template while still blanket-ignoring the secrets file.

### What you should adopt

- **Never commit real tokens.** Even a revoked token in git history is a footgun for compliance audits.
- **Never use environment-variable defaults that fall through to placeholders.** If `CANVAS_ADMIN_API_TOKEN` is unset, the script must fail loudly, not silently send `""` as the token.
- **Validate config before the first HTTP call.** See `load_config()` — it builds a list of *all* missing fields and exits before any network activity.

---

## 3. No secrets in error messages

When Phase 1 (user listing) fails with `401`/`403`/`404`, the script prints a *hint* about what's likely wrong — but never echoes the token, the URL with query string, or any credential-bearing data:

```python
log.error("Failed to list users (HTTP %s).", status)
if status in (401, 403):
    log.error("Check that CANVAS_ADMIN_API_TOKEN belongs to an admin "
              "with read access to the account.")
```

Compare with the naive version that would leak in real engagements:

```python
# BAD — exposes the token and full request context
log.error(f"Request failed: {exc.request.headers}")
```

### What you should adopt

- When surfacing errors to humans, write *advice* (what to check), not *evidence* (what was sent).
- Use `exc.response.status_code` not `repr(exc)` — the latter often includes the request URL with auth params.

---

## 4. Bounded retry — script can't be DoS'd by itself

A defensive coding feature that also has security implications: a malformed `Retry-After` header (date string, year-2099 timestamp, negative number) could otherwise stall a script for hours. We cap:

```python
MAX_RETRY_DELAY = 60        # seconds per retry wait
MAX_ATTEMPTS = 6            # total retries per request
REQUEST_TIMEOUT = 60        # socket-level timeout
```

Worst-case wall time per request: `6 × 60 = 360 seconds = 6 minutes`. After that, the user is skipped, the run continues.

### What you should adopt

- **Always cap retry delays.** Trusting `Retry-After` blindly is how scripts get stuck for days.
- **Always set a socket timeout.** `requests` has no default timeout; without one a hung connection blocks forever.
- **Make all loops finite.** Use `for attempt in range(MAX_ATTEMPTS)`, not `while True`.

---

## 5. Atomic file writes — no partial-data corruption

The output write is two-step: write to a temp file, then atomically rename into place. A crash during `json.dumps` cannot leave a half-written `conversations.json` that overwrites a previous good export:

```python
json_tmp = json_file.with_suffix(json_file.suffix + ".tmp")
json_tmp.write_text(json.dumps(conversations, indent=2), encoding="utf-8")
json_tmp.replace(json_file)   # atomic on same filesystem
```

The `try/except` cleans up `.tmp` files if anything fails, so they don't accumulate over time.

### What you should adopt

- **`Path.replace()` (Python ≥3.4) is atomic on POSIX *and* Windows.** Use it for any output that must be all-or-nothing.
- **Same-filesystem requirement:** the temp file must be on the same volume as the target. Hence `output/conversations.json.tmp`, not `/tmp/...`.
- **Clean up on failure** — orphan `.tmp` files accumulating is a smell, and on some filesystems they hold locks.

---

## 6. Graceful Ctrl+C — partial work is not lost

Pressing Ctrl+C cancels pending workers but preserves the in-memory results collected so far, which are then written atomically. The exit code (130) tells callers (CI, cron) that the run was interrupted, not successful.

```text
14:05:33  WARNING  Interrupted — cancelling pending workers ...
14:05:33  WARNING  Interrupted — writing partial results (1,847 conversations from 412 users so far).
14:05:33  WARNING  Run was INTERRUPTED — output reflects partial data.
```

### What you should adopt

- **Long-running scripts should make Ctrl+C *useful*, not just abortive.** Catch it at the orchestration layer, persist what's been done, exit with a meaningful code.
- **The shared state must be owned above the cancellable scope.** In our case `by_id` and `skipped` are owned by `main()`, not by the worker function — so they survive the exception.
- **Use exit code 130 (`128 + SIGINT`)** so shell pipelines can detect "interrupted" distinctly from "crashed."

---

## 7. Thread-safe by design, not by accident

Phase 2 runs 5+ workers in parallel against shared state. The thread-safety story is explicit:

- **`requests.Session` is shared across workers.** Safe for concurrent GETs; it gives us free HTTPS connection pooling.
- **`merge_lock` (a `threading.Lock`) guards `by_id` and `skipped`.** Every read-modify-write happens inside `with merge_lock:`.
- **The progress counter uses `itertools.count()` consumed under the lock** so each log line gets a unique, monotonic index — no two workers ever print `[5/1247]` twice.
- **The `RateLimitGate` has its own internal lock** for the shared 429 timestamp list.

### What you should adopt

- **Don't share mutable state without a lock, even if "it works in testing."** Race conditions surface under load and are devastating to debug.
- **Use locks at the smallest possible scope.** Our merge_lock is held for ~microseconds — only the dict update, not the HTTP call.
- **Document concurrency invariants in comments.** "This is consumed under the lock" prevents the next dev from optimizing it into a race.

---

## 8. Global rate-limit cooldown — won't hammer Canvas

When 3+ workers hit `429 Too Many Requests` within a 10-second window, *all* workers pause for 30 seconds. This is a courteous-citizen feature: aggressive scripts that ignore 429 can get tokens revoked, IPs blacklisted, or trigger institution-wide rate-limit policy changes that hurt other tools.

### What you should adopt

- **Treat 429 as a contract, not a suggestion.** The server is telling you to slow down.
- **Jitter your backoff.** Pure `2^attempt` causes thundering-herd retries — all parallel workers slam the server at the same moment again.
- **Coordinate backoff across workers.** A shared cooldown gate prevents the situation where worker A succeeds while B–E retry into the throttle.

---

## 9. Sandboxed permissions on the API token

The script *requests* exactly the permissions it needs and nothing more:

| Permission             | Needed for                                |
| ---------------------- | ----------------------------------------- |
| `Users - act as`       | Masquerade (`as_user_id` query parameter) |
| Account-level read     | Listing users in the account              |

It does **not** need write access, course management, billing, SIS imports, or developer-key admin. When generating the token, the admin can verify these are the only permissions their role grants.

### What you should adopt

- **Principle of least privilege.** A token with course-write access used by a read-only script is one bug away from data loss.
- **Use Developer Keys (with OAuth2 scopes) for production automation,** not personal access tokens. Personal tokens inherit your *entire* role; scoped Developer Keys can be limited to specific endpoints.

---

## 10. The masquerade audit trail is preserved

Canvas logs every `as_user_id` call against the admin user who made it. This is a *feature* of using masquerade: there's a permanent record of "admin X read user Y's inbox at time Z," visible to other admins.

The script does nothing to hide or obscure this. If you adapt this code for your institution:

- **Make the masquerade activity visible to compliance/legal/IT.** The audit log will show a burst of `as_user_id` calls during a run — that should be expected and documented, not surprising.
- **Document the export in your records-management policy** if your jurisdiction has one (FERPA in the US, GDPR in the EU, etc.).

---

## Summary checklist

If you're using this script as a starting point for your own Canvas tooling, the security properties to preserve are:

- [ ] Bearer token in headers only, never in URLs or logs
- [ ] `.env*` files gitignored, with `.env.*.example` re-included
- [ ] Config validated before any HTTP call
- [ ] All retry delays bounded with a hard cap
- [ ] All HTTP calls have an explicit timeout
- [ ] File writes are atomic (temp + rename)
- [ ] Ctrl+C preserves partial work and exits with code 130
- [ ] Shared state has explicit locking with a documented scope
- [ ] 429 responses trigger jittered backoff AND a shared cooldown
- [ ] Token has minimum-required permissions only
- [ ] Masquerade calls are expected to appear in the institution audit log

---

## Reporting a security issue

If you find a real security problem in this example (e.g. an accidental token leak path, a way to trick the script into hitting an attacker-controlled URL), please open an issue marked **`security`** on the repository. For sensitive disclosures, contact the repo owner directly rather than filing a public issue.
