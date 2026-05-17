# Example — Per-User Inventories (Cyber Security)

Scripts in this folder walk every user in the account and pull per-user data useful for breach-forensics work.

## Available scripts

| Script                             | Endpoint                                    | Forensic question it answers                               |
| ---------------------------------- | ------------------------------------------- | ---------------------------------------------------------- |
| [`fetch_logins.py`](fetch_logins.py)| `GET /api/v1/users/:id/logins`              | "Did anyone add a backdoor login method to a legitimate user?" |

---

## fetch_logins.py

For every user in the account, list every login (authentication method) registered against them. A "login" in Canvas-speak is a way the user can authenticate — SAML, LDAP, manual password, SIS-imported, etc. Most users have exactly one; **attackers compromising a single account often add their own second login** (e.g. a manual password) so they can still get in after the user changes their primary password.

### Why this matters

Diff today's inventory against a known-good baseline. Any new login row you didn't create is a strong indicator of persistence. Things to look for:

- A user with `authentication_provider_type=canvas` (manual password) when your institution is exclusively SAML/LDAP.
- A login `created_at` during or shortly after the suspected breach window.
- A `unique_id` that doesn't match the user's real institutional username.

### Setup

Account admin token able to view users and their logins. No masquerade required.

### Running

```powershell
# default — writes output/user_logins.{json,csv}, 5 parallel workers
python src/users/fetch_logins.py

# dated snapshot
python src/users/fetch_logins.py -o snapshots\logins\2026-05-18

# slower run, fewer workers (gentler on Canvas)
python src/users/fetch_logins.py -w 2

# specific institution
python src/users/fetch_logins.py -i 42
```

### Flags

| Flag                        | Description                                                          | Default   |
| --------------------------- | -------------------------------------------------------------------- | --------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                          | `output/` |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod`      | —         |
| `-w`, `--workers N`         | Parallel workers for per-user fetches. Use `1` for serial.           | `5`       |
| `-v`, `--verbose`           | Enable debug logging                                                 | off       |

### Output

| File                 | What                                                                          |
| -------------------- | ----------------------------------------------------------------------------- |
| `user_logins.json`   | Object keyed by user id; each value is the array of login objects             |
| `user_logins.csv`    | One row per login (a user with 2 logins → 2 rows; user fields duplicated)     |

### CSV columns

`user_id`, `user_name`, `user_login_id`, `user_workflow_state`, `user_last_login`, `login_id`, `login_account_id`, `auth_provider_id`, `authentication_provider_type`, `unique_id`, `sis_user_id`, `integration_id`, `workflow_state`, `declared_user_type`, `created_at`, `updated_at`.

### Performance

Same scale and rate-limit defenses as the Conversations example — N+1 API calls (one account-user walk + one per user), `ThreadPoolExecutor`, bounded retry, global 429 cooldown, partial-results-preserved Ctrl+C.

For 10,000 users with 5 workers, expect roughly 10–20 minutes.

### Failure handling

| Scenario                       | Behavior                                                         | Exit code |
| ------------------------------ | ---------------------------------------------------------------- | --------- |
| Missing env vars               | Logs missing names, fails before any HTTP call                   | `2`       |
| `401`/`403` on Phase 1         | Logs hint about admin token requirements                         | `2`       |
| `404` on Phase 1               | Logs hint about wrong account id                                 | `2`       |
| `401`/`403`/timeout per user   | That user skipped, run continues                                 | `0`       |
| Empty user list                | Warned, nothing to write                                         | `0`       |
| Write error                    | Temp files cleaned up                                            | `3`       |
| **Ctrl+C**                     | Pending workers cancelled; **partial results are still written** | `130`     |
| Unexpected exception           | Full traceback logged                                            | `1`       |
