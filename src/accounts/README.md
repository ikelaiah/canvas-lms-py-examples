# Example — Account Inventory Snapshots (Cyber Security)

Scripts in this folder produce **point-in-time snapshots** of who has privileged access to a Canvas account. They're designed to be:

- **Run on a schedule** (daily / weekly cron job),
- **Diffed against the previous run** to catch unauthorized changes,
- **Cheap and fast** — single-endpoint, no per-user fan-out.

These are essential post-incident hygiene checks: after a breach, you want to confirm nothing was *left behind* (rogue admins, stolen tokens, attacker-added contact channels).

## Available scripts

| Script                                              | Endpoint                                           | Forensic question it answers                            |
| --------------------------------------------------- | -------------------------------------------------- | ------------------------------------------------------- |
| [`fetch_admins.py`](fetch_admins.py)                | `GET /api/v1/accounts/:id/admins`                  | "Who has admin rights *right now*?"                     |
| [`fetch_developer_keys.py`](fetch_developer_keys.py)| `GET /api/v1/accounts/:id/developer_keys`          | "What API/OAuth keys could attackers use to come back?" |

---

## fetch_admins.py

Lists every admin assignment on the account — each row is "user X holds role Y." A user with multiple admin roles appears once per role.

### Setup

See the [top-level README](../../README.md) for shared setup. This script needs an admin token able to view admins.

### Running

```powershell
# default — writes output/admins.{json,csv}
python src/accounts/fetch_admins.py

# specific institution
python src/accounts/fetch_admins.py -i 42

# dated snapshot folder for easier diffing
python src/accounts/fetch_admins.py -o snapshots\admins\2026-05-18
```

### Diffing snapshots

A common workflow during an investigation:

```powershell
# Snapshot today
python src/accounts/fetch_admins.py -o snapshots\admins\2026-05-18

# Tomorrow, snapshot again
python src/accounts/fetch_admins.py -o snapshots\admins\2026-05-19

# Diff with any standard tool — git, diff, or Excel "Compare files"
git diff --no-index snapshots\admins\2026-05-18\admins.json snapshots\admins\2026-05-19\admins.json
```

Any new admin row in the newer snapshot that you didn't deliberately grant is a **red flag**.

### CSV columns

`user_id`, `user_name`, `user_login_id` (often the email), `role`, `role_id`, `workflow_state`, `sis_user_id`.

### Flags

| Flag                        | Description                                                     | Default   |
| --------------------------- | --------------------------------------------------------------- | --------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                     | `output/` |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod` | —         |
| `-v`, `--verbose`           | Enable debug logging                                            | off       |

---

## fetch_developer_keys.py

Lists every developer key / OAuth application registered on the root account. Stolen tokens are the #1 mechanism attackers use to maintain access *after* the initial breach is contained, so this inventory is critical post-incident.

> 🔐 **This output contains sensitive data.** Each key's full `api_key` secret is included in the JSON response by default. The output file should be treated as sensitive credential material:
>
> - The `output/` folder is already gitignored — don't move the file elsewhere without thinking.
> - **Encrypt at rest** if the file is to be retained.
> - **Purge after the audit** is complete.
> - For sharing with non-IR staff, pass `--redact-secrets` to replace each `api_key` with `<redacted>`.

### Setup

Token must be a **root-account admin**. Sub-account admin tokens cannot list developer keys.

### Running

```powershell
# default — includes api_key secrets in the JSON
python src/accounts/fetch_developer_keys.py

# safer for sharing — replaces secrets with <redacted>
python src/accounts/fetch_developer_keys.py --redact-secrets

# dated snapshot folder
python src/accounts/fetch_developer_keys.py -o snapshots\devkeys\2026-05-18
```

### What to look for

After running, eyeball the output for anything you don't recognize:

| Red flag                                  | What it might mean                                                  |
| ----------------------------------------- | ------------------------------------------------------------------- |
| A key whose `name` you don't recognize    | Attacker-created persistence mechanism                              |
| A key with `workflow_state` = `active` you thought you'd disabled | Attacker re-enabled it after you "removed" it           |
| A `redirect_uri` pointing to an unfamiliar domain | OAuth flow being hijacked to capture tokens                 |
| `last_used_at` activity outside your team's hours | Token being used by someone external                       |
| `email` doesn't match the listed `user_id`'s actual email | Key created with falsified contact info                |

### CSV columns

`id`, `name`, `email`, `user_id`, `user_name`, `workflow_state`, `created_at`, `developer_key_account_binding_workflow_state`, `redirect_uri`, `redirect_uris`, `vendor_code`, `client_credentials_audience`, `api_key_present` (boolean — `true` only when the JSON contains the secret), `last_used_at`.

### Flags

| Flag                        | Description                                                                    | Default   |
| --------------------------- | ------------------------------------------------------------------------------ | --------- |
| `-o`, `--output-dir DIR`    | Folder to write output into                                                    | `output/` |
| `-i`, `--institution-id ID` | Canvas account id; overrides `CANVAS_ACCOUNT_ID` in `.env.prod`                | —         |
| `--redact-secrets`          | Replace `api_key` values with `<redacted>` in **both** JSON and CSV output     | off       |
| `-v`, `--verbose`           | Enable debug logging                                                           | off       |

---

## Failure handling

Both scripts share the standard defensive patterns from this repo — bounded retry, jittered backoff, global 429 cooldown, atomic temp+rename writes, meaningful exit codes (`2` config, `3` write error, `130` Ctrl+C). See [docs/SECURITY.md](../../docs/SECURITY.md) for details.

## Troubleshooting

| Symptom                                            | Likely cause                                              |
| -------------------------------------------------- | --------------------------------------------------------- |
| `401 Unauthorized`                                 | Token is wrong, expired, or revoked                       |
| `403 Forbidden` on `fetch_admins.py`               | Token's user is not an account admin                      |
| `403 Forbidden` on `fetch_developer_keys.py`       | Token is a sub-account admin (need root-account admin)    |
| `404` on either                                    | Wrong `CANVAS_ACCOUNT_ID`                                 |
| Empty result list                                  | Genuinely no admins/keys (rare) or token scoped wrong account |
