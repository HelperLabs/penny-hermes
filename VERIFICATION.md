# Release verification: 0.2.0

Partly filled 2026-11-15 from offline checks (C2) and the 2026-11-14 production sign-in check (V3, run against 0.1.0 plus a stub with the 0.2 `oauth:` block). Blank cells are not passing results. Record ids, counts, statuses, and timings only. Do not include tokens, account ids, queries, messages, notes, or server response bodies.

Release commit:

Verification date: 2026-11-15 (offline); live checks pending

Verifier: Claude (agent), for Helper Labs

Hermes main commit: `26cd2e6d8`

Hermes floor tag and commit: `v0.22.3` (`5b147ab0`)

Python version: 3.14.7

| Check | Result | Evidence or limitation |
| --- | --- | --- |
| Unit and real-host integration suite on Hermes main | Pass | 207 tests, OK (3 live tests skipped) |
| Same suite on Hermes v0.22.3 | Pass | 207 tests, OK (3 live tests skipped) |
| Manifest validation on both runtimes | Pass | `Validation passed.` on both |
| Admission scan and review of warnings | Pass, one warning | Security scan `safe`. Warning: `config_schema.py` imports `plugins.memory.config_schema`, which the checker lists as private although the memory-provider guide documents `config_schema.py` |
| No core override; public Hermes APIs | Pass | `no core override` check passes |
| Workflow YAML parses | Pass | `yaml.safe_load` |
| Public unauthenticated tools/list returns 401 | | |
| OAuth discovery endpoints and refresh/PKCE declarations | | |
| Public catalog property names match all four bundled verbs | | |
| Picker setup writes client id; named setup limitation disclosed | Pass | V3: the picker path wrote `PENNY_OAUTH_CLIENT_ID` from the default; `hermes memory setup penny` skips the schema, and the README says so |
| Live browser sign-in, callback, and authenticated session start | Pass (V3, stub) | Production, throwaway account; `hermes auth status` logged in; MCP `initialize` 200, `tools/list` 200 with 7 tools. Repeat on the release build in C3 |
| Grant refresh through Hermes | Pass (V3, stub) | `hermes auth refresh` issued a new token; access tokens last 24 hours |
| Profile loads once; late profile and whole-block budget | | |
| Current-prompt recall and previous-prompt fallback | | |
| Recall latency median in seconds (sample count required) | | |
| Recall latency 90th percentile in seconds (review if over 3) | | |
| Capture reaches ingest with Clerk authorization | Partial | V3: `POST /api/ingestTranscript` with the Clerk token returned `ok: true`. The release build's sender is untested live; it needs `accountTag` on the server (#2358, not yet promoted) |
| Captured messages become searchable after background processing | | |
| Credential scrub in capture and automatic queries | | |
| Default tools; compact tools; Space refusals and filtering | | |
| Owner DM accepted; group and stranger refused (live Telegram) | | |
| Slack group DM refused; email sender authentication required | | |
| Signal alternate id bound to author; WhatsApp alternate refused | | |
| Delegation captured locally and refused from gateways | | |
| Queue survives restart; cap, retries, 413 split, and 429 wait | | |
| Turns before the account is known wait and deliver once; account switch refuses old batches | | |
| Off-record reply drops queue and stops session capture | | |
| Capture off stops new turns; existing queue behavior disclosed | | |
| Compression preserves root; new conversation changes root | | |
| Two-copy warning with separate Penny MCP connection | | |
| Local logout; server revocation; missing grant stops requests | | |
| Local outbox permissions and no private content in logs | | |
| Synthetic live data cleaned up; test grant revoked | | |
| One week of playground use reviewed | | |
| README support, terms, and privacy links checked | | |
| Release pin, version, capability declaration, and disclosure agree | | |

Use the commands in [README.md](README.md#development) with an empty temporary `HERMES_HOME` and Hermes on `PYTHONPATH`. Install Hermes dependencies with `uv sync --frozen --python 3.14`. Run the full suite and validator on each Hermes revision. Ordinary tests skip live probes unless `PENNY_LIVE=1`.

Public live probes use no credentials and make no writes. They cannot prove authenticated session start, private-only behavior, ingest, grant refresh, or account switching. Those need a separate authorized live run with synthetic data. Record failures and unchecked items without treating an offline pass as live verification.

For latency, record the count, median, and 90th percentile from the authorized measurement run. Do not attach the prompts or notes. Review a 90th percentile over three seconds before release.
