"""Penny memory provider: private recall and selected saves through public MCP."""

from __future__ import annotations

import json
import hashlib
import time
import logging
import queue
import threading
from pathlib import Path
from datetime import datetime

from agent.memory_provider import MemoryProvider, RecallStatus, spawn_context_thread
from hermes_constants import get_hermes_home

from agent.secret_scope import get_secret
from hermes_cli.plugin_provider_requests import ProviderNotSignedIn
from .penny_client import PennyClient, PennyError
from . import penny_config, penny_senders, penny_prompt, penny_query, penny_recall, penny_tools
from . import penny_state
from .penny_outbox import Outbox
from .penny_sender import Sender
from .penny_capture import turn_messages, delegation_message, batch_id
from .penny_scrub import scrub
from .penny_gate import GATEWAY_PLATFORMS, LOCAL_PLATFORMS, Turn, Decision, allowed
from gateway.session_context import get_session_env

_log = logging.getLogger(__name__)
_RECALL_TIMEOUT = 3.0
_MAX_QUERY_CHARS = 4000
_MAX_NOTE_CHARS = 20000
# Retry session start while a captured turn is waiting to learn its account.
_IDENTITY_RETRY_SECONDS = 2
_IDENTITY_RETRY_MAX_SECONDS = 60
# Turns held in memory because no account has ever been confirmed in this Hermes home.
_MAX_WAITING_BYTES = 5_000_000
_MAX_WAITING_SECONDS = 3600

_SCHEMAS = [
    {"name": "penny_profile", "description": "Read your Penny core memory and assistant persona before answering from your preferences or history.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "penny_search", "description": "Search your private Penny notes for past decisions, work, and context. The search query is sent to Penny's cloud.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string", "maxLength": _MAX_QUERY_CHARS},
         "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, "required": ["query"], "additionalProperties": False}},
    {"name": "penny_remember", "description": "Save a selected durable memory to your private Penny notes. Include exactly three natural questions this note would answer. Save facts and decisions, with uncertainty stated; exclude passwords, credentials and raw transcripts. This sends the note to Penny's cloud.",
     "parameters": {"type": "object", "properties": {
         "content": {"type": "string", "maxLength": _MAX_NOTE_CHARS},
         "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
         "confidence": {"type": "number", "minimum": 0, "maximum": 1},
         "sample_questions": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}},
         "required": ["content", "sample_questions", "confidence"], "additionalProperties": False}},
]


_MAX_RECORDED_TURNS = 4096


def _email_sender_check_on():
    """True when Hermes's email adapter drops mail whose From: fails authentication.

    That is Hermes's default; an operator can turn it off (platforms.email.require_authenticated_sender:
    false, or EMAIL_TRUST_FROM_HEADER=true), and then From: is whatever the sender wrote. Fails closed.
    """
    try:
        from gateway.config import Platform, load_gateway_config
        from utils import is_truthy_value
        platform_config = load_gateway_config().platforms.get(Platform.EMAIL)
        extra = platform_config.extra if platform_config is not None else {}
        if "require_authenticated_sender" in extra:
            return is_truthy_value(extra["require_authenticated_sender"], default=False)
        return not is_truthy_value(str(get_secret("EMAIL_TRUST_FROM_HEADER") or "").strip(), default=False)
    except Exception:
        return False


def _private_notes(value, *, allow_unlabeled=False):
    # Search may fan out to Spaces. Only positively private results enter this provider.
    items = value if isinstance(value, list) else value.get("results", []) if isinstance(value, dict) else []
    return [item for item in items if isinstance(item, dict) and (
        isinstance(item.get("scope"), dict) and item["scope"].get("kind") == "private"
        or allow_unlabeled and "scope" not in item and not any(key in item for key in ("workspaceId", "author", "sharedVia")))]


def _private_save_confirmed(value):
    if (not isinstance(value, dict) or not set(value).issubset({"ok", "failed", "receipts"})
        or not isinstance(value.get("ok"), list) or len(value["ok"]) != 1
        or not isinstance(value["ok"][0], str) or not value["ok"][0].strip()
        or value.get("failed") != []):
        return False
    receipts = value.get("receipts", {})
    if not isinstance(receipts, dict):
        return False
    if not receipts:
        return True  # Legacy private writes returned only the successful note ID.
    memory_id = value["ok"][0]
    if set(receipts) != {memory_id}:
        return False
    receipt = receipts[memory_id]
    return (isinstance(receipt, dict) and set(receipt) == {"status", "memoryId"}
        and receipt["status"] == "saved" and receipt["memoryId"] == memory_id)


class PennyMemoryProvider(MemoryProvider):
    def __init__(self):
        self._home = Path(get_hermes_home())
        self._client = PennyClient()
        self._allowed = False
        self._decision = Decision("refused", "author_unknown")
        self._email_sender_verified = False
        self._platform = ""
        self._agent_context = ""
        self._initialized = False
        self._session_id = ""
        self._profile = None
        self._account_tag = None
        self._remembered_tag = None
        self._waiting = []
        self._identity_retry_at = None
        self._identity_failures = 0
        self._profile_ready = threading.Event()
        self._profile_refresh = threading.Event()
        self._profile_delivered = False
        self._prompt_wait_used = 0.0
        self._recall = {}
        self._status = None
        self._lock = threading.RLock()
        self._account_lock = threading.RLock()
        self._root = ""
        self._roots = {}
        self._turns = {}
        self._consumed_turns = set()
        self._capture_serial = {}
        self._off_record = set()
        self._outbox = None
        self._sender = None
        self._sender_thread = None
        self._jobs = queue.Queue(maxsize=2)
        self._pending = set()
        self._completions = {}
        self._stop = threading.Event()
        self._worker = None
        self._signed_in: bool | None = None
        self._warning_callback = None
        self._signin_warned = False
        self._generation = 0
        self._catalog = None
        self._duplicate_warned = False

    @property
    def name(self):
        return "penny"

    def is_available(self):
        try:
            return bool(get_secret("PENNY_OAUTH_CLIENT_ID"))
        except (OSError, ValueError):
            return False

    def unavailable_reason(self):
        return "Run hermes memory setup and choose penny, then: hermes auth add penny:mypenny"

    def get_config_schema(self):
        owners = (
            "Only your own direct messages from these platform:user-id pairs are eligible; "
            "use ids, never display names, e.g. telegram:7654321. "
            "Enter comma-separated pairs. Empty disables Penny in chat apps."
        )
        try:
            senders = json.loads((Path(get_hermes_home()) / "penny" / "senders.json").read_text(encoding="utf-8"))
            if isinstance(senders, list):
                pairs = penny_config._owner_ids(senders)[:5]
                if pairs:
                    owners += " Hermes recently saw these senders: " + ", ".join(pairs)
        except (OSError, ValueError, UnicodeError):
            pass  # An optional hint must never prevent setup or expose file contents.
        return [
            {"key": "client_id", "env_var": "PENNY_OAUTH_CLIENT_ID", "default": "gp5BYA7KMCFWBq9k",
             "description": "Penny for Hermes OAuth client id (public; the default is Penny's)"},
            {"key": "capture", "choices": ["on", "off"], "default": "on",
             "description": "With capture on, each turn's messages including tool output go to Penny's cloud. "
                            "Search queries and saved notes also go to Penny's cloud. Data is encrypted at rest "
                            "and read by Penny's background model to write notes."},
            {"key": "tools", "choices": ["default", "compact"], "default": "default",
             "description": "Penny's own tools or compact tools"},
            {"key": "owner_ids", "default": "", "description": owners},
        ]

    def save_config(self, values, hermes_home):
        # Hermes also passes non-secret env fields here; never persist the client id.
        penny_config.save(hermes_home, {key: values[key] for key in ("capture", "tools", "owner_ids") if key in values})

    def initialize(self, session_id, **kwargs):
        self._platform = kwargs.get("platform", "cli")
        self._agent_context = kwargs.get("agent_context", "primary")
        self._home = Path(kwargs.get("hermes_home", get_hermes_home()))
        penny_state.private_directory(self._home)
        self._off_record.update(penny_state.load_off_record(self._home))
        self._config = penny_config.load(self._home)
        self._catalog = penny_tools.load_catalog(self._home)
        if not self._duplicate_warned and penny_tools.detect_duplicate_mcp(self._home):
            _log.warning('Penny duplicate MCP configuration detected duplicate=true; choose one integration.')
            self._duplicate_warned = True
        self._email_sender_verified = self._platform == "email" and _email_sender_check_on()
        self._client = PennyClient()
        self._session_id = session_id
        # initialize's parent id describes forks, not necessarily compression.
        # A rebuilt primary agent may supply only the current child session id.
        self._roots = penny_state.load_lineage(self._home)
        self._root = penny_state.resolve_root(self._roots, session_id)
        self._remembered_tag = None if self._account_tag else penny_state.load_account(self._home)
        self._outbox = Outbox(self._home)
        self._sender = Sender(self)
        self._warning_callback = kwargs.get("warning_callback")
        self._initialized = True
        # A gateway cannot disclose account memory before this turn has an author.
        self._set_decision(self._turn_decision(None, False))
        self._start_worker()
        self._start_sender()

    def _start_sender(self):
        # capture: off sends nothing, including turns queued before it was turned off.
        if (self._allowed and not self._stop.is_set() and self._sender_thread is None
                and self._config.capture != "off" and self.is_available()):
            self._sender_thread = spawn_context_thread(self._sender.run, name="penny-sender")
            self._sender_thread.start()

    def _single_author(self, author_id):
        if not author_id:
            return False
        if self._platform in GATEWAY_PLATFORMS:
            # New Hermes exports the live actor (empty after a multi-sender merge).
            # Older Hermes has no such variable; preserve its per-turn author contract.
            actor = get_session_env("HERMES_SESSION_ACTOR_ID", None)
            if actor is not None and actor != str(author_id):
                return False
        return True

    def _turn_decision(self, author_id, author_is_bot):
        alternate = None
        # Signal's adapter binds sourceUuid from the SAME envelope as sourceNumber.
        # USER_ID is a route identity, so require it to agree with this turn's author.
        # WhatsApp's adapters do not populate user_id_alt in this Hermes version.
        if (self._platform == "signal" and author_id
                and get_session_env("HERMES_SESSION_USER_ID") == str(author_id)):
            alternate = get_session_env("HERMES_SESSION_USER_ID_ALT") or None
        return allowed(Turn(
            self._agent_context, self._platform,
            get_session_env("HERMES_SESSION_CHAT_TYPE"),
            str(author_id) if author_id else None, bool(author_is_bot), self._single_author(author_id),
            chat_id=get_session_env("HERMES_SESSION_CHAT_ID"), author_id_alt=alternate,
            sender_verified=self._email_sender_verified if self._platform == "email" else True,
        ), self._config.owner_ids)

    def _set_decision(self, decision):
        with self._lock:
            was_allowed = self._allowed
            self._decision = decision
            self._allowed = decision.status == "ok"
            if was_allowed and not self._allowed:
                # Invalidate work queued by a previous, authorized turn.
                self._generation += 1
                self._profile = None
                self._profile_ready.set()  # Wake any prompt waiting on the refused turn.
                self._profile_ready = threading.Event()
                self._profile_delivered = False
                self._recall.clear()
                self._status = None
        if not was_allowed and self._allowed and self._worker is not None:
            self._enqueue("profile", "")

    def _start_worker(self):
        if not self._allowed or self._stop.is_set() or self._worker is not None or not self.is_available():
            return
        self._worker = spawn_context_thread(self._run, name="penny-recall")
        self._worker.start()
        self._enqueue("profile", "")

    def on_turn_start(self, turn_number, message, **kwargs):
        if not self._initialized:
            return
        author_id = kwargs.get("author_id")
        decision = self._turn_decision(author_id, kwargs.get("author_is_bot", False))
        with self._lock:
            serial = max(turn_number, self._capture_serial.get(self._root, 0) + 1)
            self._capture_serial[self._root] = serial
            # Keep many digests: forgetting a conflicting old author could make repeated text
            # look uniquely authorized to a very late sync. A long-running gateway still needs
            # a bound, and a sync arrives within a turn or two, so the oldest are dropped past it.
            self._turns[(self._session_id, serial)] = (
                self._message_key(message), decision, self._root, serial, self._account_tag, author_id)
            while len(self._turns) > _MAX_RECORDED_TURNS:
                oldest = self._turns.pop(next(iter(self._turns)))
                self._consumed_turns.discard((oldest[2], oldest[3]))
        self._set_decision(decision)
        if self._platform not in LOCAL_PLATFORMS:
            try:
                penny_senders.record(
                    self._home, self._platform, author_id,
                    chat_type=get_session_env("HERMES_SESSION_CHAT_TYPE"),
                    chat_id=get_session_env("HERMES_SESSION_CHAT_ID"),
                    author_is_bot=kwargs.get("author_is_bot", False))
            except OSError:
                pass  # Setup hints must never affect authorization or disclose error details.
        self._start_worker()
        self._start_sender()

    def system_prompt_block(self):
        if not self._allowed:
            return ""
        with self._lock:
            ready = self._profile_ready
            generation = self._generation
            remaining = max(0.0, _RECALL_TIMEOUT - self._prompt_wait_used)
        before = time.monotonic()
        ready.wait(remaining)
        with self._lock:
            if generation == self._generation:
                # Hermes builds the prompt before on_turn_start; carry this cost
                # across that hook, then spend only the remainder in prefetch.
                self._prompt_wait_used += time.monotonic() - before
            if (not self._allowed or self._stop.is_set() or self._signed_in is False
                    or generation != self._generation):
                return ""
            profile = self._profile
            self._profile_delivered = profile is not None
            return penny_prompt.build(
                self._session_id, self._platform if self._platform not in LOCAL_PLATFORMS else "",
                profile, self._config.tools,
            )

    def _enqueue(self, kind, query, session_id="", *, generation=None):
        with self._lock:
            if (not self._allowed or self._stop.is_set() or self._signed_in is False
                    or generation is not None and generation != self._generation):
                return None
            key = (self._generation, kind, session_id, query)
            if key in self._pending:
                return self._completions.get(key)
            done = threading.Event()
            if kind == "search" and (session_id, query) in self._recall:
                done.set()
                return done
            try:
                self._jobs.put_nowait(key)
            except queue.Full:
                return None
            self._pending.add(key)
            self._completions[key] = done
            return done

    def _run(self):
        while not self._stop.is_set():
            if self._profile_refresh.is_set():
                # Retry enqueue after a full queue or a completing profile job.
                self._enqueue("profile", "")
            self._retry_identity()
            try:
                generation, kind, session, query = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    if not self._allowed or self._stop.is_set() or self._signed_in is False or generation != self._generation:
                        continue
                    client = self._client
                if kind == "profile":
                    zone = datetime.now().astimezone().tzinfo
                    zone_name = getattr(zone, "key", None) or getattr(zone, "zone", None)
                    value = self._call(client, "penny_session_start", {
                        "tz": zone_name if isinstance(zone_name, str) and zone_name else "UTC",
                    })
                    profile = value.get("global", []) if isinstance(value, dict) else []
                    with self._lock:
                        if not self._stop.is_set() and generation == self._generation and self._allowed:
                            self._profile = profile if isinstance(profile, list) else []
                    # Optional catalog work shares the profile job and its turn gate.
                    with self._account_lock:
                        with self._lock:
                            refresh = (not self._stop.is_set() and self._allowed
                                       and generation == self._generation and self._signed_in is not False)
                            current = self._catalog
                        if refresh:
                            catalog = penny_tools.refresh_catalog(client, self._home, current)
                            with self._lock:
                                if not self._stop.is_set() and self._allowed and generation == self._generation:
                                    self._catalog = catalog
                else:
                    notes = self._search(query, 5, client=client, graph_traversal=False)
                    with self._lock:
                        # Never mix results between queries or sessions; keep a small bounded cache.
                        if self._stop.is_set() or generation != self._generation:
                            continue
                        self._recall[(session, query)] = notes
                        while len(self._recall) > 8:
                            del self._recall[next(iter(self._recall))]
            except Exception:
                # Deliberately omit exception details: upstream errors can embed credentials or notes.
                _log.warning("Penny background recall failed; explicit memory tools can retry.")
            finally:
                with self._lock:
                    if kind == "profile" and generation == self._generation:
                        self._profile_ready.set()
                    if kind == "profile" and not self._account_tag:
                        delay = min(_IDENTITY_RETRY_MAX_SECONDS,
                                    _IDENTITY_RETRY_SECONDS * 2 ** min(self._identity_failures, 9))
                        self._identity_failures += 1
                        self._identity_retry_at = time.monotonic() + delay
                    key = (generation, kind, session, query)
                    self._pending.discard(key)
                    done = self._completions.pop(key, None)
                    if done is not None:
                        done.set()
                self._jobs.task_done()

    def _retry_identity(self):
        """Ask again who is signed in, but only while a captured turn needs the answer."""
        with self._lock:
            if (self._account_tag or self._identity_retry_at is None
                    or time.monotonic() < self._identity_retry_at):
                return
            self._expire_waiting()
            if self._waiting or self._outbox.oldest() is not None:
                if self._enqueue("profile", "") is not None:
                    self._identity_retry_at = None  # Set again if this attempt fails too.

    @staticmethod
    def _is_auth_error(error):
        # P1 converts HTTP 401/403 into this fixed, content-free PennyError.
        return isinstance(error, ProviderNotSignedIn) or (
            isinstance(error, PennyError) and str(error) ==
            "Penny authorization failed. Run: hermes auth add penny:mypenny")

    def _not_signed_in(self, client):
        with self._account_lock:
            client.reset_session()
            with self._lock:
                self._signed_in = False
                self._profile = None
                self._account_tag = None
                # The next sign-in may be someone else, so unconfirmed turns cannot wait for it.
                self._remembered_tag = None
                self._drop_waiting(len(self._waiting))
                self._profile_delivered = False
                self._profile_ready.set()
                self._recall.clear()
                self._status = None
                warn = not self._signin_warned
                self._signin_warned = True
        if warn and self._warning_callback:
            try:
                self._warning_callback("Penny is not signed in. Run: hermes auth add penny:mypenny")
            except Exception:
                _log.warning("Penny sign-in warning could not be displayed.")

    def _call(self, client, name, arguments):
        with self._account_lock:
            if name == "penny_session_start":
                self._profile_refresh.clear()
            try:
                value = client.call(name, arguments)
            except Exception as error:
                if self._is_auth_error(error):
                    self._not_signed_in(client)
                raise
            with self._lock:
                self._signed_in = True
                # Identity belongs to the account, even when the requesting turn is stale.
                if name == "penny_session_start" and not self._stop.is_set():
                    meta = value.get("meta", {}) if isinstance(value, dict) else {}
                    tag = meta.get("accountTag") if isinstance(meta, dict) else None
                    tag = tag if isinstance(tag, str) and tag else None
                    if self._account_tag and tag and self._account_tag != tag:
                        client.reset_session()
                        self._generation += 1
                        self._profile = None
                        self._profile_ready.set()
                        self._profile_ready = threading.Event()
                        self._profile_delivered = False
                        self._recall.clear()
                        self._status = None
                        self._profile_refresh.set()
                    self._account_tag = tag
                    if tag:
                        self._remembered_tag = None
                        self._identity_retry_at = None
                        self._identity_failures = 0
                        try:
                            penny_state.save_account(self._home, tag)
                        except OSError:
                            _log.warning("Penny could not remember the account for the next start.")
                        self._release_waiting()
            if (name == "penny_edit" and arguments.get("entityType") == "session"
                    and arguments.get("record") == "off" and isinstance(value, dict)
                    and value.get("offRecord") is True
                    and value.get("sessionId") == arguments.get("sessionId")):
                self._mark_off_record(arguments["sessionId"])
            if self._sender:
                self._sender.wake.set()
            return value

    def _search(self, query, limit, *, client=None, graph_traversal=None):
        client = client or self._client
        arguments = {"target": "search", "query": query, "limit": limit}
        if graph_traversal is not None:
            arguments["graphTraversal"] = graph_traversal
        value = self._call(client, "penny_read", arguments)
        items = value if isinstance(value, list) else []
        allow_unlabeled = False
        if any(isinstance(item, dict) and "scope" not in item for item in items):
            # Penny's no-membership OAuth lane predates scope labels. Prove the account has
            # no readable Spaces for each such response; never infer this from absence or
            # from session_start's best-effort feature flag.
            try:
                scopes = self._call(client, "penny_read", {"target": "projects", "view": "scopes", "limit": 1})
                allow_unlabeled = (isinstance(scopes, dict) and scopes.get("scopes") == []
                    and scopes.get("coverage") == "complete" and "nextCursor" in scopes and scopes["nextCursor"] is None)
            except ProviderNotSignedIn:
                raise
            except Exception:
                pass
        return _private_notes(value, allow_unlabeled=allow_unlabeled)

    def _recorded_turn(self, session, message, *, capture=False):
        digest = self._message_key(message)
        root = penny_state.resolve_root(self._roots, session) if capture else None
        matches = [record for (sid, _), record in self._turns.items()
                   if (record[2] == root if capture else sid == session) and record[0] == digest]
        if capture and self._platform in LOCAL_PLATFORMS:
            return next((record for record in matches
                         if (record[2], record[3]) not in self._consumed_turns), None)
        return matches[0] if len(matches) == 1 else None

    def queue_prefetch(self, query, *, session_id=""):
        with self._lock:
            if not self._allowed or self._decision is None or self._decision.status != "ok":
                return
            generation = self._generation
            session = session_id or self._session_id
            record = self._recorded_turn(session, query)
            if record is None or record[1].status != "ok":
                return
            if self._platform in GATEWAY_PLATFORMS and not self._single_author(record[5]):
                return
        derived = penny_query.derive_search_query(query)
        if derived is not None:
            self._enqueue("search", derived, session, generation=generation)

    def prefetch(self, query, *, session_id=""):
        with self._lock:
            self._status = None
            if (not self._allowed or self._decision is None or self._decision.status != "ok"
                    or self._stop.is_set() or self._signed_in is False):
                return ""
            generation = self._generation
            session = session_id or self._session_id
            remaining = max(0.0, _RECALL_TIMEOUT - self._prompt_wait_used)
            self._prompt_wait_used = 0.0
        derived = penny_query.derive_search_query(query)
        done = None
        completed = False
        if derived is not None:
            done = self._enqueue("search", derived, session, generation=generation)
            if done is not None:
                completed = done.wait(remaining)
        with self._lock:
            # Recheck after the wait: a refusal or session switch invalidates even a ready answer.
            if (not self._allowed or self._decision is None or self._decision.status != "ok"
                    or self._stop.is_set() or self._signed_in is False
                    or generation != self._generation):
                return ""
            source_query = derived
            notes = []
            previous_prompt = False
            if derived is not None:
                notes = self._recall.pop((session, derived), [])
                if not completed and not notes:
                    previous = next((key for key in reversed(self._recall) if key[0] == session), None)
                    if previous is not None:
                        source_query = previous[1]
                        notes = self._recall.pop(previous)
                        previous_prompt = True
            profile = self._profile if not self._profile_delivered else None
            if profile is not None:
                self._profile_delivered = True
            profile_text = penny_prompt.build(
                self._session_id, self._platform if self._platform not in LOCAL_PLATFORMS else "",
                profile, self._config.tools,
            ) if profile else None
            text = penny_recall.format(notes, query=source_query or "",
                                       previous_prompt=previous_prompt, profile=profile_text)
            if text:
                count = len(penny_recall.note_lines(notes))
                self._status = RecallStatus(provider_label="Penny", count=count, glyph="P")
            profile_missing = self._profile is None
        if profile_missing:
            self._enqueue("profile", "", generation=generation)
        return text

    def recall_status(self):
        return self._status

    @staticmethod
    def _message_key(message):
        # Hermes can redact before sync. Use the same credential scrub on both sides.
        return hashlib.sha256(scrub(message).encode("utf-8", errors="surrogatepass")).digest()

    def _mark_off_record(self, root):
        # Call under the account lock so no sender can pass the stop marker.
        with self._lock:
            self._off_record.add(root)
            try:
                self._off_record.update(penny_state.mark_off_record(self._home, root))
            finally:
                self._waiting = [item for item in self._waiting if item[2]["sessionId"] != root]
                self._outbox.drop_session(root)

    def _append_capture(self, rows, root, serial, recorded_tag):
        """Queue a turn for the account it belongs to. Call under the provider lock.

        Before Penny has answered, that is the account last confirmed in this Hermes home: the
        sender holds the batch until the account is known and drops it if it is a different one.
        With no such account, the turn waits in memory for this process to learn it.
        """
        if root in self._off_record:
            return
        batch = {"batchId": batch_id(root, serial), "sessionId": root,
                 "projectKey": f"chat://hermes/{root}", "accountTag": recorded_tag,
                 "messages": rows, "attempts": 0}
        self._release_waiting()  # Keep turns in order when an earlier disk write failed.
        current = self._account_tag or self._remembered_tag
        if current:
            self._outbox.append(dict(batch, accountTag=recorded_tag or current))
            self._sender.wake.set()
            return
        size = len(json.dumps(batch, separators=(",", ":")))
        self._waiting.append((time.monotonic(), size, batch))
        self._expire_waiting()
        total, over = sum(item[1] for item in self._waiting), 0
        while total > _MAX_WAITING_BYTES:
            total -= self._waiting[over][1]
            over += 1
        self._drop_waiting(over)

    def _drop_waiting(self, count):
        if count:
            del self._waiting[:count]
            _log.warning("Penny account not confirmed; waiting turns dropped=%d", count)

    def _expire_waiting(self):
        oldest = time.monotonic() - _MAX_WAITING_SECONDS
        self._drop_waiting(sum(item[0] < oldest for item in self._waiting))

    def _release_waiting(self):
        """Move waiting turns to the outbox now that their account is known."""
        if not self._account_tag:
            return
        self._expire_waiting()
        while self._waiting:
            batch = self._waiting[0][2]
            # A turn that began under a known account keeps it; the sender drops it on a mismatch.
            try:
                self._outbox.append(dict(batch, accountTag=batch["accountTag"] or self._account_tag))
            except OSError:
                _log.warning("Penny could not queue waiting turns; the next turn retries.")
                return
            del self._waiting[0]

    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None, turn_author=None):
        if not self._initialized or self._config.capture == "off" or self._stop.is_set():
            return
        with self._lock:
            if self._signed_in is False:
                return
            session = session_id or self._session_id
            record = self._recorded_turn(session, user_content, capture=True)
            if self._platform in LOCAL_PLATFORMS and record is None:
                return
            if turn_author is not None:
                author = turn_author if isinstance(turn_author, dict) else {}
                decision = self._turn_decision(author.get("id"), author.get("is_bot", False))
            else:
                decision = record[1] if record else None
                if record and self._platform in GATEWAY_PLATFORMS and not self._single_author(record[5]):
                    decision = Decision("refused", "multiple_authors")
            if decision is None or decision.status != "ok":
                return
            root = record[2] if record else (self._root if session == self._session_id else self._roots.get(session))
            if root is None or root in self._off_record:
                return
            if record:
                serial = record[3]
                tag = record[4]
            else:
                serial = self._capture_serial.get(root, 0) + 1
                self._capture_serial[root] = serial
                tag = None
            rows = turn_messages(user_content, assistant_content, messages, now_ms=int(time.time() * 1000))
            self._append_capture(rows, root, serial, tag)
            if record and self._platform in LOCAL_PLATFORMS:
                self._consumed_turns.add((record[2], record[3]))

    def on_delegation(self, task, result, *, child_session_id="", **kwargs):
        if not self._initialized or self._config.capture == "off" or self._stop.is_set():
            return
        # A late result has no reliable gateway turn/author binding.
        if self._platform not in LOCAL_PLATFORMS or self._agent_context != "primary":
            return
        with self._lock:
            if not self._allowed or self._signed_in is False or self._root in self._off_record:
                return
            serial = self._capture_serial.get(self._root, 0) + 1
            self._capture_serial[self._root] = serial
            row = dict(delegation_message(task, result), timestamp=int(time.time() * 1000))
            self._append_capture([row], self._root, serial, None)

    def flush_now(self, timeout):
        if self._sender is None:
            return True
        deadline = time.monotonic() + max(0, timeout)
        self._sender.wake.set()
        while self._waiting or self._outbox.oldest() is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._stop.is_set():
                return False
            self._stop.wait(min(.01, remaining))
        return True

    def on_session_end(self, messages):
        self.flush_now(4.5)

    def on_pre_compress(self, messages):
        return ""

    def on_memory_write(self, action, target, content, metadata=None):
        pass  # Already present in the turn's tool messages.

    def get_tool_schemas(self):
        # Hermes may ask before initialize or after the background catalog refresh.
        config = self._config if self._initialized else penny_config.load(self._home)
        if config.tools == "compact":
            return list(_SCHEMAS)
        catalog = self._catalog if self._catalog is not None else penny_tools.load_catalog(self._home)
        return [penny_tools.to_hermes_schema(tool) for tool in catalog]

    def handle_tool_call(self, tool_name, args, **kwargs):
        if not self._allowed or self._stop.is_set():
            return json.dumps({"error": "Penny is available only in your own direct messages."})
        try:
            client = self._client
            if not isinstance(args, dict):
                raise ValueError()
            if tool_name in penny_tools.TOOL_NAMES:
                if self._signed_in is False:
                    return json.dumps({"error": "Penny is not signed in. Run: hermes auth add penny:mypenny"})
                arguments = penny_tools.guard(tool_name, args, root_session_id=self._root)
                value = self._call(client, tool_name, arguments)
                if tool_name == "penny_read" and arguments.get("target") == "search":
                    value = _private_notes(value)
                elif tool_name == "penny_read":
                    # Every other read can carry Space items too; drop anything labelled shared.
                    value = penny_tools.strip_shared(value)
            elif tool_name == "penny_profile":
                if args:
                    raise ValueError()
                arguments = penny_tools.guard('penny_read', {'target': 'profile'}, root_session_id=self._root)
                value = penny_tools.strip_shared(self._call(client, 'penny_read', arguments))
            elif tool_name == "penny_search":
                if set(args) - {"query", "limit"}:
                    raise ValueError()
                query = args.get("query")
                limit = args.get("limit", 5)
                if not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_CHARS or type(limit) is not int or not 1 <= limit <= 10:
                    raise ValueError()
                # The strict argument whitelist above is the compact boundary. Reuse
                # recall's private filter and legacy no-readable-Spaces proof.
                value = self._search(query, limit, client=client, graph_traversal=False)
            elif tool_name == "penny_remember":
                if set(args) - {"content", "tags", "sample_questions", "confidence"}:
                    raise ValueError()
                content = args.get("content")
                questions = args.get("sample_questions")
                tags = args.get("tags", [])
                confidence = args.get("confidence")
                if (not isinstance(content, str) or not content.strip() or len(content) > _MAX_NOTE_CHARS
                    or not isinstance(questions, list) or len(questions) != 3
                    or any(not isinstance(q, str) or not q.strip() or len(q) > 500 for q in questions)
                    or not isinstance(tags, list) or len(tags) > 10
                    or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 100 for tag in tags)
                    or type(confidence) not in (int, float) or not 0 <= confidence <= 1):
                    raise ValueError()
                note = {"content": content, "tags": tags, "confidence": confidence,
                        "sampleQuestions": questions, "source": "hermes"}
                arguments = penny_tools.guard('penny_write', {'entityType': 'note', 'notes': [note]},
                                              root_session_id=self._root)
                value = self._call(client, 'penny_write', arguments)
                if not _private_save_confirmed(value):
                    return json.dumps({"error": "Penny did not confirm that the note was saved. Check your notes before retrying."})
            else:
                return json.dumps({"error": "Unknown Penny tool."})
            return json.dumps({"result": value}, ensure_ascii=False)
        except penny_tools.Refused as error:
            return json.dumps({"error": str(error)})
        except (ValueError, TypeError):
            return json.dumps({"error": "Invalid Penny tool arguments."})
        except ProviderNotSignedIn:
            return json.dumps({"error": "Penny is not signed in. Run: hermes auth add penny:mypenny"})
        except PennyError:
            return json.dumps({"error": "Penny memory request failed. Retry or run this plugin's login again."})
        except Exception:
            return json.dumps({"error": "Penny memory request failed. Retry or reconnect."})

    def on_session_switch(self, new_session_id, **kwargs):
        with self._lock:
            parent = kwargs.get("parent_session_id")
            if parent and not kwargs.get("reset", False):
                self._roots = penny_state.remember_lineage(self._home, new_session_id, parent)
            else:
                self._roots = penny_state.load_lineage(self._home)
            self._root = penny_state.resolve_root(self._roots, new_session_id)
            self._session_id = new_session_id
            self._prompt_wait_used = 0.0
            self._generation += 1
            self._profile = None
            self._profile_ready.set()
            self._profile_ready = threading.Event()
            self._profile_delivered = False
            self._recall.clear()
        self._status = None
        if self._allowed and self._signed_in is not False:
            self._enqueue("profile", "")

    def shutdown(self):
        self._stop.set()
        self._profile_ready.set()
        if self._sender:
            self._sender.wake.set()
        if self._sender_thread:
            self._sender_thread.join(timeout=1)
        if self._worker:
            self._worker.join(timeout=1)
        with self._lock:
            self._profile = None
            self._release_waiting()
            self._drop_waiting(len(self._waiting))
            self._account_tag = None
            self._recall.clear()
        self._status = None


def register(ctx):
    ctx.register_memory_provider(PennyMemoryProvider())
