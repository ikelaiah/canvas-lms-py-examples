# Canvas LMS — API Examples

A growing collection of Python examples for the [Canvas LMS REST API](https://developerdocs.instructure.com/services/canvas), focused on real-world institution-wide data extraction with proper pagination, rate-limit handling, and CSV/JSON output.

> 🔐 **Learning the defensive coding patterns?** See [docs/SECURITY.md](docs/SECURITY.md) for a walkthrough of the security and reliability features that apply across every example here — token handling, log hygiene, bounded retries, atomic writes, thread safety, and more.

---

## Examples in this repo

### Content / messaging exports

| Example                                                                      | What it does                                                                                                                                   |
| ---------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| [`src/conversations/`](src/conversations/README.md) — fetch_conversations.py | Retrieves all **Inbox** conversations (the envelope-icon messages) across an institution. **NOT** the per-course Chat tool. JSON + CSV output. |
| [`src/courses/`](src/courses/README.md) — fetch_discussions.py               | Retrieves all **discussion topics** (and optionally top-level entries) from every course in the institution. No masquerade required.           |

### Cyber-security / breach-forensics exports

| Example                                                                      | What it does                                                                                                                          |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| [`src/audit/`](src/audit/README.md) — fetch_authentication_log.py            | Forensic timeline of every login (and login attempt) in a date range. **The primary breach-investigation endpoint.**                  |
| [`src/audit/`](src/audit/README.md) — fetch_grade_changes.py                 | Every grade-change event across every course in a date range — tamper detection.                                                      |
| [`src/accounts/`](src/accounts/README.md) — fetch_admins.py                  | Snapshot of every admin assignment on the account. Diff daily to catch rogue admins.                                                  |
| [`src/accounts/`](src/accounts/README.md) — fetch_developer_keys.py          | Snapshot of every developer key / OAuth app on the account. Catches stolen-token persistence mechanisms.                              |
| [`src/users/`](src/users/README.md) — fetch_logins.py                        | Every login (auth method) for every user. Catches backdoor manual-password logins added to legitimate accounts.                       |

### Shared helpers

All scripts use [`src/common/`](src/common/) for HTTP retry, pagination, config loading, atomic file writes, and the global rate-limit cooldown gate. Adding a new example means writing only the endpoint-specific bits — boilerplate stays in one place.

> ℹ️ The two earliest examples (`fetch_conversations.py` and `fetch_discussions.py`) still carry their own copy of the helpers — they were written before `src/common/` existed and haven't been migrated yet. They work fine; migrating them is opportunistic cleanup.

Each example has its **own README** in its subfolder explaining what the script does, when to use it (and when *not* to), and any specific caveats. Start there before running anything.

---

## Shared setup (do this once)

### 1. Install dependencies

```powershell
pip install -r requirements.txt
```

Requires Python 3.10 or newer.

### 2. Get a Canvas API token

Sign in to Canvas as an **admin** user, then:

1. Click your profile picture → **Settings**
2. Scroll to **Approved Integrations**
3. Click **+ New Access Token**
4. Give it a purpose, optionally set an expiry, click **Generate Token**
5. Copy the token immediately — you cannot view it again

> Reference: [How do I manage API access tokens in my user account?](https://community.instructure.com/en/kb/articles/662901-how-do-i-manage-api-access-tokens-in-my-user-account)
>
> ⚠️ The token inherits your user's permissions. Some examples need an **admin** token (with specific permissions like *"Users - act as"*). Check each example's README for requirements.

### 3. Find your account id

The root account id is usually `1`. To confirm, sign in as admin and look at the URL of the **Admin** page — `https://your-institution.instructure.com/accounts/1` means the root account id is `1`.

### 4. Create `.env.prod`

Copy the template and fill in real values:

```powershell
Copy-Item .env.prod.example .env.prod
```

Edit `.env.prod`:

```dotenv
CANVAS_BASE_URL=https://your-institution.instructure.com
CANVAS_ADMIN_API_TOKEN=your_admin_api_token_here
CANVAS_ACCOUNT_ID=1
```

| Variable                 | Description                                  |
| ------------------------ | -------------------------------------------- |
| `CANVAS_BASE_URL`        | Your Canvas instance URL, no trailing slash  |
| `CANVAS_ADMIN_API_TOKEN` | Admin access token from step 2               |
| `CANVAS_ACCOUNT_ID`      | Root account id (typically `1`)              |

> 🔒 `.env.prod` is gitignored. **Never commit real tokens.** See [docs/SECURITY.md](docs/SECURITY.md) for the secrets-handling rationale.

---

## Common patterns across examples

Every example in this repo is built on the same defensive-coding foundation:

- **Paginated GET via Canvas's `Link` headers** (1-indexed, follow `rel="next"`).
- **Bounded retry with jittered backoff** on `429` and `5xx`, capped at 60s per wait.
- **Global rate-limit cooldown** — when many 429s arrive together, all workers pause.
- **Atomic file writes** — temp file + rename, so a crash mid-write can't corrupt a previous good output.
- **Per-item failure isolation** — one failed user doesn't kill an export of 10,000.
- **Ctrl+C preserves partial results** — interrupt and you still keep what was collected.
- **Token never appears in logs or URLs** — only in the `Authorization` header.

These are the same patterns you should adopt in your own Canvas tooling. The full walkthrough with code references is in [docs/SECURITY.md](docs/SECURITY.md).

---

## Project structure

```text
.
├── src/
│   ├── common/                      # shared HTTP / retry / config / output helpers
│   │   ├── config.py
│   │   ├── http.py
│   │   └── output.py
│   ├── conversations/
│   │   ├── fetch_conversations.py   # Inbox/Conversations exporter (masquerade-based)
│   │   └── README.md
│   ├── courses/
│   │   ├── fetch_discussions.py     # Discussion topics exporter
│   │   └── README.md
│   ├── audit/
│   │   ├── fetch_authentication_log.py  # forensic login timeline
│   │   ├── fetch_grade_changes.py       # grade-tamper detection
│   │   └── README.md
│   ├── accounts/
│   │   ├── fetch_admins.py          # admin-rights inventory snapshot
│   │   ├── fetch_developer_keys.py  # API/OAuth key inventory snapshot
│   │   └── README.md
│   └── users/
│       ├── fetch_logins.py          # per-user auth method inventory
│       └── README.md
├── docs/
│   └── SECURITY.md                  # defensive-coding & security walkthrough
├── output/                          # generated; per-example output lands here
├── .env.prod                        # your secrets (gitignored)
├── .env.prod.example                # config template
├── requirements.txt                 # Python dependencies
├── .gitignore
├── LICENSE                          # MIT
└── README.md                        # this file
```

Scripts resolve `.env.prod` and the default `output/` folder relative to the project root, so they work regardless of the directory you invoke them from.

---

## License

This repo is released under the [MIT License](LICENSE) — use it freely in your own work, commercial or otherwise. Attribution is appreciated but not required.

## Contributing

This repo is intended as a learning resource. Issues and pull requests are welcome — especially for new examples that demonstrate other Canvas API endpoints with the same defensive-coding patterns.

For **security issues**, see the reporting guidance at the bottom of [docs/SECURITY.md](docs/SECURITY.md).
