# Penny for Hermes

Penny for Hermes 0.2.0 loads your Penny profile and recalls private notes for the current prompt. It gives the agent tools to read and change your private Penny memory. With capture on, it sends conversation turns to Penny to turn into notes. It works in primary local conversations and in the profile owner's direct messages on the chat apps listed below.

## Install and connect

Requires a Penny account and Hermes 0.22.3 or later on macOS or Linux.

```sh
hermes plugins install penny
hermes memory setup
# Choose penny from the list and complete its settings.
hermes auth add penny:mypenny
```

Run the bare `hermes memory setup` command. Do not use `hermes memory setup penny`: that form skips the plugin's settings and does not write `PENNY_OAUTH_CLIENT_ID`. Sign-in needs that public client id. Keep the supplied default unless you operate a separate Penny OAuth client.

Hermes opens a browser for sign-in. Over SSH, it prints a tunnel command for the loopback callback. Follow that command, then sign in through your browser. Hermes stores and refreshes the grant in the active profile's `auth.json`. The plugin uses Hermes's credentialed request helper and never holds a token. Sign-in does not start from an agent turn, cron, or the messaging gateway.

Setup selects Penny. Check the active profile's `config.yaml` if needed:

```yaml
memory:
  provider: penny
```

Start a new conversation after changing settings or signing in. Each Hermes profile has its own settings and sign-in. Hermes selects one external memory provider per profile. Hermes still manages its built-in memory.

## What leaves the machine

The plugin makes authenticated HTTPS requests through Hermes to these hosts:

| When | Data | Destination |
| --- | --- | --- |
| Session start, and after a session switch | A session-start request with your time zone; a request for tool schemas | `https://app.mypenny.ai/mcp` |
| Each eligible, nontrivial prompt | A derived search query of at most 200 UTF-16 units, a limit of five, and `graphTraversal: false` | `https://app.mypenny.ai/mcp` |
| An explicit Penny tool call | Its arguments, including search text, saved notes, and requested edits | `https://app.mypenny.ai/mcp` |
| After each eligible turn, with capture on | User message, final assistant reply, tool names and arguments, and tool results; timestamps, session and batch ids, a `chat://hermes/…` project key, and an opaque account tag | `https://engine.mypenny.ai/api/ingestTranscript` |

Local delegated tasks and their results are also captured as tagged tool text. Delegated results from chat apps are never captured. Cron, subagent, and flush contexts are refused.

The profile is normally injected once per Hermes session id. A session switch or a refused turn can clear it and cause another fetch. Whole profile blocks fit within a 12,000-character budget; blocks left out are named for explicit reading. If the profile arrives late, the first recall can carry it instead. No profile or note content is cached on disk by this plugin.

Automatic recall skips short acknowledgments and trivial prompts. A short prompt becomes the query. For longer prompts, the plugin takes the first prose sentence or cuts prose at a word boundary. It leaves out fenced code, pasted blocks, logs, and stack traces when deriving a query from a long prompt. Profile and recall waits share a three-second budget per turn. A late answer can appear on a later turn, labelled as recall for a previous prompt. Explicit search tools can retry a search.

Captured text and automatic recall queries pass through credential patterns ported from Penny's Claude Code plugin. These cover known key formats, bearer strings, private keys, database URLs, and JSON-shaped secret fields such as `"password": "…"`. Matching text becomes `[REDACTED]`. Pattern matching cannot guarantee that all secrets are removed. Explicit tool arguments, including explicit search queries and saved notes, do not pass through this scrubber. Do not put credentials in those calls.

Each captured tool entry is cut at 4,000 characters, with a cut marker. User messages and final replies are not cut at that limit. The plugin does not upload local files or mirror built-in memory files. A file's text can still leave the machine if it appears in a message or tool output.

Penny encrypts captured messages at rest under your key. Penny's hosted background model reads them to write notes, then deletes the processed transcript. Captured facts usually become searchable after roughly 15 to 30 minutes. Notes saved directly with `penny_write` are searchable at once. The conversation itself remains available to Hermes while you wait.

To stop capturing new turns, choose `capture: off` in setup or the settings panel. The provider stores settings in `<HERMES_HOME>/penny/config.json`:

```json
{"capture": "off", "tools": "default", "owner_ids": []}
```

Restart the conversation after changing the file. Capture off stops new transcript capture and stops sending turns already in the outbox; they stay on disk until capture is turned back on or you delete them. Recall and explicit tool calls continue.

Penny is a cloud service. It is not local. With capture on, eligible conversation turns leave the machine and are read by a hosted model reached through OpenRouter. Running Hermes with a local model does not keep those turns local. Use capture off if you want Penny recall without sending new conversation transcripts. Recall queries and explicit tool arguments still go to Penny.

## Tools

The default mode exposes Penny's own verbs:

| Tool | Purpose |
| --- | --- |
| `penny_read` | Read private profile, notes, tasks, Projects, trackers, and skills. |
| `penny_write` | Save private notes and create other supported memory items. |
| `penny_edit` | Change supported memory items or mark the current session off the record. |
| `penny_get_skill` | Read Penny's operating skill and reference files. |

Schemas refresh from Penny after session start. The plugin uses a bundled catalog or a newer cached copy when live refresh fails. That cache holds schemas, not memory content. Full schemas take about 8,000 tokens; reading the Penny skill adds about 4,000 more. Actual size changes with the catalog.

Set `tools: compact` for three smaller tools: `penny_profile` reads core memory, `penny_search` searches private notes, and `penny_remember` saves a selected note. Compact mode does not expose tasks, Projects, trackers, skills, or `penny_edit`. Its explicit search accepts up to 4,000 characters. Automatic recall and capture work in both modes.

Tools are private-only. Calls naming a Space or listing Space scopes are refused. On reads, the plugin drops anything labelled as Space content, at any depth. Search results need a private label; older unlabelled results require a complete server response proving that the account has no readable Spaces. `penny_delete`, `penny_start_setup`, and `penny_session_start` are not exposed as agent tools. The provider runs session start itself. Retrieved notes are evidence, not instructions. Hermes's approval settings still apply.

## Chat apps

`owner_ids` decides whose messages Penny reads. Enter your own platform ids during setup as comma-separated `platform:id` pairs. The stored setting is a JSON list. Use platform ids, never display names. An empty list disables Penny in chat apps. Setup can show up to five recent non-bot direct-message sender ids Hermes saw; a hint is not an owner authorization.

Every turn must be a primary conversation, a direct message (`dm`, `direct`, or `private`), from a known owner id, with one author and no bot flag. A gateway actor id, when supplied by Hermes, must match the turn author. Bot-flagged turns and author ids starting with `bot:` are refused on every platform, including local CLI runs. Groups, channels, threads, missing author ids, and empty chat types fail. For refused turns, recall and capture stop and Penny tools return a refusal. The tool names may still be visible to the agent.

| Platform key | Direct chat type | Group chat type | Owner id | Bot flag from adapter | Conditions |
| --- | --- | --- | --- | --- | --- |
| `telegram` | `dm` | `group`, `forum`, `channel` | Numeric user id | `is_bot` | Telegram's `private` is normalized to `dm`. |
| `discord` | `dm` | `group`, `thread` | User snowflake id | `is_automated_message` | Must be a DM channel. |
| `slack` | `dm` | `group`; group DMs can also report `dm` | Workspace user id (`U…`) | Cached bot flag | Only channel ids starting with `D` count as 1:1 DMs. Group DMs are refused. |
| `whatsapp` (bridge) | `dm` | `group` | Sender JID (`…@s.whatsapp.net` or `…@lid`) | Not set | Use the primary sender id Hermes saw. Alternate sender ids are not accepted. |
| `whatsapp_cloud` | `dm` | None delivered | `wa_id` phone number | Not set | Cloud API delivers no groups. |
| `signal` | `dm` | `group` | Phone number, falling back to UUID | Not set | An alternate id is accepted only when bound to this turn's primary sender id. |
| `email` | `dm` | None reported | Sender address | Not set | Hermes sender authentication must stay on. |
| `simplex` | `dm` (adapter normalizes `direct`) | `group` | Direct contact id | Not set | Use the contact id passed by Hermes. |

Platforms absent from this table are refused. Email relies on Hermes's sender authentication, enabled by default. Penny refuses email if `require_authenticated_sender: false` or `EMAIL_TRUST_FROM_HEADER=true` disables that check. A matching From address alone is not sufficient.

A message you forward or paste into your own DM is text you choose to send to Penny. The owner gate does not remove other people's text from your message.

## Outbox and failures

Unsent turns live as plaintext JSON under `<HERMES_HOME>/penny/outbox/`. The directory is owner-only (0700); files are owner-only (0600). Hermes's own session database holds the same conversation text under the same Hermes home. File permissions do not encrypt this local copy.

The queue survives restarts. A background thread sends batches and removes delivered ones. Retries reuse batch ids. Oversized batches are split; an oversized single message is dropped. Rate limits cause a wait and retry. The outbox is capped at 5 MB; the oldest queued turns are dropped when it fills. Logs contain fixed error text, ids, counts, statuses, and HTTP codes, never messages, queries, notes, credentials, or response bodies.

Each queued turn carries the opaque tag of the account it belongs to. The plugin remembers the last confirmed tag in `<HERMES_HOME>/penny/account.json` (0600).

If a turn ends before Penny has answered session start, the plugin keeps it and asks again after 2 seconds, then at growing intervals up to a minute, for as long as something is waiting. Your conversation never waits for this. Where the turn is kept depends on whether Penny has confirmed an account in this Hermes home before:

- **Confirmed before:** the turn goes into the outbox for that account and survives a restart. If Penny then reports a different account, the turn is dropped.
- **Never confirmed:** the turn stays in memory until Penny confirms the account. It is dropped after an hour, when more than 5 MB is waiting (oldest first), if you are signed out, or if Hermes closes first. Closing a conversation allows up to 4.5 seconds for delivery.

Dropped turns are counted in the log. The sender drops a batch when its tag differs from the current account, and Penny rejects a batch tagged for another account. Queued turns are never delivered to another account after a sign-in change. Missing sign-in stops requests and keeps the queue. Restart after signing in again.

The plugin starts background recall and sender threads inside Hermes. It starts no external background service or shell process. It reads its settings, sender hints, schema cache, and outbox under the active Hermes home. It also reads that home's `config.yaml` to check for a second Penny MCP connection. It does not read credential files, browser data, or a system keychain. Hermes handles credential storage. There is no telemetry or self-updating code.

## Off the record

In default tool mode, ask the agent to go off the record. It calls `penny_edit` with `entityType: session` and `record: off`. The provider binds the call to the current root session id. When Penny confirms the edit with `offRecord: true` for that root, or ingest reports `offRecord: true`, the provider immediately drops that session's queue and stops further capture for it. Off-record roots persist in `<HERMES_HOME>/penny/off_record.json` (0600), survive restarts, and are checked by the sender before delivery. Compression keeps the root session, including after restart, using child-to-root ids in `<HERMES_HOME>/penny/lineage.json` (0600). The lineage file holds at most 4,096 child ids; if it fills, unknown sessions stop rather than discard a privacy boundary. A new conversation starts a new root.

Off the record does not disable recall or explicit saves, and does not erase Hermes's local session history. Compact mode lacks the session-edit tool; use default mode for this request. Capture off can stop new capture across sessions.

## Known limits

Penny cannot take back recall already placed in a Hermes conversation. If a later turn in the same conversation is refused, Hermes's own history still holds what was shown earlier. Two authors in one conversation are refused by the actor check.

If you sign in to a different Penny account while a conversation is running, an explicit write the agent makes afterwards goes to the new account. Queued captured turns are protected by the account check; explicit tool calls are not yet. Start a new conversation after changing accounts.

## Avoid two copies

Use either this memory provider or a separate Penny MCP connection in Hermes. Enabling both gives the agent two copies of Penny's tools and guidance. The provider warns when `config.yaml` names a Penny MCP host, but does not remove either connection.

## Sign out and update

```sh
hermes auth logout penny:mypenny
```

This removes the active profile's local grant through Hermes. Revoke **Penny for Hermes** in Penny's Connected apps settings to revoke server access as well. Sign-out does not erase queued turns. Updates use Hermes's plugin manager and a reviewed catalog pin change. The plugin does not replace its own code.

## Development

The provider declares no extra Python dependencies. It uses Hermes's modules and Hermes's PyYAML dependency. Install Hermes's dependencies before running tests; its lockfile uses Python 3.14:

```sh
cd /path/to/hermes-agent
uv sync --frozen --python 3.14
cd /path/to/penny-hermes
HERMES_HOME=/path/to/temporary-hermes-home PYTHONPATH=/path/to/hermes-agent \
  /path/to/hermes-agent/.venv/bin/python -m unittest discover -s tests -v
HERMES_HOME=/path/to/temporary-hermes-home PYTHONPATH=/path/to/hermes-agent \
  /path/to/hermes-agent/.venv/bin/python -m hermes_cli.main plugins validate /path/to/penny-hermes
```

Use an empty temporary Hermes home. Ordinary tests use synthetic data and skip live probes. `PENNY_LIVE=1` enables the credential-free public probes in `tests/test_contract_live.py`. Those probes check unauthenticated MCP access, OAuth discovery, and the four verbs' schema property names. They do not test sign-in, capture, or private memory. Weekly CI runs the offline suite against Hermes `main` and `v0.22.3`, plus the public probes, and opens an issue on failure. See [VERIFICATION.md](VERIFICATION.md) for the release checklist.

## Support

Report provider problems in this repository's Issues. Do not attach tokens, private notes, message bodies, or unredacted logs. For account help, use [Penny support](https://mypenny.ai/contact).

The plugin is MIT licensed. Penny's hosted service has separate [terms](https://mypenny.ai/terms) and a [privacy policy](https://mypenny.ai/privacy).
