# Example — Canvas Audit Log Exports (Cyber Security)

Scripts in this folder pull Canvas's **audit logs** — the timeline data your cyber security / incident-response team needs to reconstruct what happened during a security incident.

## Available scripts

| Script                                                       | Endpoint                                                                | Forensic question it answers                                  |
| ------------------------------------------------------------ | ----------------------------------------------------------------------- | ------------------------------------------------------------- |
| [`fetch_authentication_log.py`](fetch_authentication_log.py) | `GET /api/v1/audit/authentication/accounts/:account_id`                 | "Who logged in, from where, with what user-agent — and when?" |
| [`fetch_grade_changes.py`](fetch_grade_changes.py)           | `GET /api/v1/audit/grade_change/courses/:course_id` (per course)        | "Was data tampered with while attackers had access?"          |

---

## fetch_authentication_log.py

Produces a forensic timeline of every authentication event (logins, login attempts) across the institution within a date range. Output is JSON + CSV.

### Why this is high-value

When you suspect a compromise, this log is the **ground truth** of what authentication activity actually occurred during the breach window. The cyber team can:

- **Filter by IP address** to find unfamiliar origins (geolocate, threat-intel cross-reference).
- **Group by user** to spot accounts logging in at unusual hours or from unusual locations.
- **Match against IOCs** (indicators of compromise) supplied by the breach notification.
- **Timeline-correlate** with other logs (grade changes, admin changes, page views).

### Setup

See the [top-level README](../../README.md) for shared setup. This script needs an admin token with the **"View login details"** permission, or a root-account admin role. No masquerade required.

### Running

```powershell
# default — last 30 days, written to output/
python src/audit/fetch_authentication_log.py

# specific date range (the usual incident-response shape)
python src/audit/fetch_authentication_log.py --since 2026-04-01 --until 2026-05-15

# full ISO 8601 datetimes if you have them from your IR notes
python src/audit/fetch_authentication_log.py --since 2026-04-01T03:00:00Z --until 2026-04-01T09:00:00Z

# custom output folder for one specific case
python src/audit/fetch_authentication_log.py -o exports\incident-2026-05 --since 2026-04-01
```

### Command-line flags

| Flag                        | Description                                                          | Default          |
| --------------------------- | -------------------------------------------------------------------- | ---------------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                          | `output/`        |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod`      | —                |
| `--since DATETIME`          | Earliest event to include (inclusive). `YYYY-MM-DD` or full ISO 8601 | 30 days ago      |
| `--until DATETIME`          | Latest event to include (exclusive). Same formats                    | now (UTC)        |
| `-v`, `--verbose`           | Enable debug logging                                                 | off              |
| `-h`, `--help`              | Show usage                                                           | —                |

> ⚠️ **Always pass `--since` / `--until` for production runs.** Canvas's audit log can hold years of data; an unfiltered run against a large institution returns millions of rows. The 30-day default is for ad-hoc exploration only.

### Output

| File            | What                                                                       |
| --------------- | -------------------------------------------------------------------------- |
| `auth_log.json` | JSON array of full Canvas event objects (every field Canvas returned)      |
| `auth_log.csv`  | One row per event with the fields the cyber team typically needs (below)   |

CSV columns: `id`, `created_at`, `event_type`, `user_id`, `pseudonym_id`, `account_id`, `hostname`, `remote_ip`, `http_method`, `user_agent`, `request_id`, `session_id`.

> ℹ️ Some fields (notably `remote_ip`) appear in some Canvas versions and not others. Missing fields just produce empty cells — the schema is forgiving.

### Failure handling

Same defensive patterns as the other examples — bounded retry with jittered backoff, global 429 cooldown, atomic temp+rename writes, **Ctrl+C preserves partial results**, meaningful exit codes. See [docs/SECURITY.md](../../docs/SECURITY.md) for the full walkthrough.

### Permission troubleshooting

| Symptom                  | Likely cause                                                                  |
| ------------------------ | ----------------------------------------------------------------------------- |
| `401 Unauthorized`       | Token is wrong, expired, or revoked                                           |
| `403 Forbidden`          | Token's user lacks **"View login details"** OR root-admin role                |
| `404` on account listing | `CANVAS_ACCOUNT_ID` is wrong, or token user has no admin role on that account |
| Empty `events` array     | Date range is outside Canvas's retention window for this log type             |

---

---

## fetch_grade_changes.py

Walks every course in the account and pulls its grade-change audit log for the given date range. Useful for tamper detection — students compromising teacher accounts to alter their own marks is one of the most common attack motivations in education.

### Why grade-change auditing matters

Even when a breach is external (not a student attack), surfacing all grade mutations during the breach window is a baseline integrity check. Diff against records from your SIS / gradebook backups.

### Setup for fetch_grade_changes.py

Token needs the **"View grade change audit log"** permission OR root-account admin role.

### Running fetch_grade_changes.py

```powershell
# default — last 30 days, every course in the account
python src/audit/fetch_grade_changes.py

# investigation window
python src/audit/fetch_grade_changes.py --since 2026-04-01 --until 2026-05-15

# specific institution, dated snapshot
python src/audit/fetch_grade_changes.py -i 42 -o snapshots\grade-audit\2026-05-18
```

### Flags for fetch_grade_changes.py

| Flag                        | Description                                                     | Default     |
| --------------------------- | --------------------------------------------------------------- | ----------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                     | `output/`   |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod` | —           |
| `-w`, `--workers N`         | Parallel workers for per-course fetches                         | `5`         |
| `--since DATETIME`          | Earliest event (YYYY-MM-DD or ISO 8601)                         | 30 days ago |
| `--until DATETIME`          | Latest event (YYYY-MM-DD or ISO 8601)                           | now (UTC)   |
| `-v`, `--verbose`           | Enable debug logging                                            | off         |

### Output of fetch_grade_changes.py

| File                  | What                                                                               |
| --------------------- | ---------------------------------------------------------------------------------- |
| `grade_changes.json`  | Object keyed by course id; each value is the array of grade-change events          |
| `grade_changes.csv`   | One row per event with course context inline                                       |

### CSV columns for fetch_grade_changes.py

`id`, `created_at`, `course_id`, `course_name`, `assignment_id`, `student_id`, `grader_id`, `event_type`, `grade_before`, `grade_after`, `score_before`, `score_after`, `excused_before`, `excused_after`, `graded_anonymously`, `version_number`, `request_id`.

### What to look for in grade-change events

| Red flag                                                    | What it might mean                                          |
| ----------------------------------------------------------- | ----------------------------------------------------------- |
| `event_type` = `grade_change.created` outside teacher hours | Grading from an unusual time-of-day origin                  |
| `grader_id` doesn't match the course's instructor           | Account misuse or impersonation                             |
| Large `grade_before → grade_after` jump (e.g. 30 → 95)      | Suspicious magnitude — worth correlating with the auth log  |
| Many grade changes from one `request_id`                    | Bulk tampering session                                      |

