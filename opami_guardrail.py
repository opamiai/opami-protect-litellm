"""
Opami Protect plugin for the LiteLLM gateway.

What it does, per conversation:
- before the model call, replaces private details with labels such as [PERSON_1], keeping the
  same label for the same person, company or project from the first message to the last;
- after the model call, puts the real values back in the answer, streamed or not;
- sends to the Opami Protect API only the text it has not seen before, together with the
  conversation's label table; the API names the labels and returns the updated table.

The label table and the cache of masked messages stay in this gateway: in memory, or in your Redis
(encrypted) when OPAMI_REDIS_URL is set. The Opami Protect API stores nothing.

Config (litellm config.yaml):

    guardrails:
      - guardrail_name: "opami-protect"
        litellm_params:
          guardrail: opami_guardrail.OpamiProtect
          mode: [pre_call, post_call]
          api_key: os.environ/OPAMI_API_KEY
          default_on: true

Environment: OPAMI_API_KEY, OPAMI_BASE_URL, OPAMI_MODEL, OPAMI_EXCLUDE (comma separated),
OPAMI_REDIS_URL, OPAMI_CONVERSATION_TTL (seconds, default 3600), OPAMI_CONCURRENCY (default 4),
OPAMI_DEADLINE (seconds all the API calls of one request may take together, default 100),
OPAMI_ATTACHMENTS (allow or block: what to do with files and images, which cannot be masked).
"""
__version__ = "0.1.0"

import asyncio
import contextvars
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

log = logging.getLogger("opami_guardrail")

DEFAULT_API_BASE = "https://api-protect.opami.ai"
DEFAULT_MODEL = "protect-v1"
MAX_TEXT = 18_000  # the API takes 20,000 characters per call
LABEL_RX = re.compile(r"\[[^\[\]\s]{1,48}_\d+\]")
PARTIAL_RX = re.compile(r"\[[^\[\]\s]{0,48}$")

def values_of(table):
    """label -> the words it stands for: the first entry of each label in the table."""
    out = {}
    for e in (table or {}).get("entries") or []:
        out.setdefault(e["placeholder"], e["text"])
    return out


def restore(text, values):
    """`text` with every known label replaced by the value it stands for. Unknown labels stay."""
    if not text or not values:
        return text
    values = {k.upper(): v for k, v in values.items()}
    return LABEL_RX.sub(lambda m: values.get(m.group(0).upper(), m.group(0)), text)


def holdback(text):
    """How many trailing characters could be the start of a label that is not complete yet."""
    m = PARTIAL_RX.search(text)
    return len(m.group(0)) if m else 0


def split_text(text, limit=MAX_TEXT):
    """`text` in pieces of at most `limit` characters, cut at a line break or a space when there is one."""
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        cut = cut + 1 if cut > limit // 2 else limit
        parts.append(text[:cut])
        text = text[cut:]
    parts.append(text)
    return parts


TEXT_PARTS = {"text", "input_text", "output_text", "tool_use", "tool_result", "function_call", "function_call_output",
              "refusal", "thinking", "redacted_thinking", "reasoning", "summary_text"}


def _has_attachment(request_data):
    """Whether the request carries something that is not text: an image, a file, audio. Looks inside
    every message, also inside tool results and other nested parts."""
    def walk(value, depth=0):
        if depth > 12:
            return True  # too deep to judge: treat as not text
        if isinstance(value, list):
            return any(walk(v, depth + 1) for v in value)
        if isinstance(value, dict):
            if "type" in value and value["type"] not in TEXT_PARTS:
                return True
            return any(walk(value.get(k), depth + 1) for k in ("content", "output") if k in value)
        return False
    return any(walk(m.get("content")) or walk(m.get("output")) for key in ("messages", "input")
               for m in (request_data.get(key) if isinstance(request_data.get(key), list) else []) if isinstance(m, dict))


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _set(obj, name, value):
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def _escaped(values):
    """The values as they sit inside a JSON string."""
    return {k: json.dumps(v, ensure_ascii=False)[1:-1] for k, v in values.items()}


class _Stream:
    """One streamed string, an answer or a tool call's arguments: restores the labels in it and holds
    back the end of a delta that could be the start of a label, so no half label reaches the client."""

    def __init__(self, values, as_json=False):
        # inside the JSON of tool-call arguments a value is escaped, so the arguments stay valid JSON
        self.values = _escaped(values) if as_json else values
        self.held = self.raw = self.out = ""
        self.template = None  # the last chunk or event of this string, to build the one that releases the held end

    def feed(self, delta):
        self.raw += delta
        text = self.held + delta
        keep = holdback(text)
        self.held = text[len(text) - keep:]
        out = restore(text[:len(text) - keep], self.values)
        self.out += out
        return out

    def flush(self):
        text, self.held = self.held, ""
        out = restore(text, self.values)
        self.out += out
        return out


# ---------------- stores ----------------

class LockTimeout(Exception):
    pass


class MemoryStore:
    """Conversations in this process's memory. Fine for one gateway worker. An entry that has not been
    used for `ttl` seconds is dropped the next time the store is used. Pointers (small records that lead
    to a conversation) are kept apart from conversations and do not count against their cap."""

    def __init__(self, ttl, max_conversations=10_000, max_pointers=100_000):
        self.ttl, self.max, self.max_pointers = ttl, max_conversations, max_pointers
        self.data = OrderedDict()  # conv -> [last used, state]
        self.ptrs = OrderedDict()
        self.locks = {}

    def _drop(self, key):
        lock = self.locks.get(key)
        if lock is not None and not lock.locked() and not getattr(lock, "_waiters", None):
            del self.locks[key]  # a lock that is held, or waited for, stays

    def _sweep(self):
        now = time.monotonic()
        for table in (self.data, self.ptrs):  # least recently used first: stop at the first live entry
            while table:
                key, e = next(iter(table.items()))
                if now - e[0] <= self.ttl:
                    break
                del table[key]
                self._drop(key)

    @asynccontextmanager
    async def lock(self, conv):
        async with self.locks.setdefault(conv, asyncio.Lock()):
            yield

    async def load(self, conv):
        self._sweep()
        for table in (self.data, self.ptrs):
            e = table.get(conv)  # a lookup never creates an entry
            if e:
                e[0] = time.monotonic()
                table.move_to_end(conv)
                return e[1]
        return None

    async def save(self, conv, state):
        self._sweep()
        table, cap = (self.ptrs, self.max_pointers) if "ptr" in state else (self.data, self.max)
        table[conv] = [time.monotonic(), state]
        table.move_to_end(conv)
        while len(table) > cap:
            old, _ = table.popitem(last=False)
            self._drop(old)


class _Sealer:
    """AES-256-GCM with a fresh random nonce per value, stored in front of the ciphertext."""

    def __init__(self, aead):
        self.aead = aead

    def encrypt(self, data):
        nonce = os.urandom(12)
        return nonce + self.aead.encrypt(nonce, data, None)

    def decrypt(self, blob):
        return self.aead.decrypt(blob[:12], blob[12:], None)


class RedisStore:
    """Conversations in Redis (6.2 or later: it uses GETEX), shared by every gateway worker and machine.
    Everything is encrypted with a key derived from the Opami API key; Redis sees no name, no value and
    no text. `lock_timeout` must be longer than the longest time one request holds a lock."""

    def __init__(self, url, ttl, secret, lock_timeout=130, client=None):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if client is None:
            import redis.asyncio as redis
            client = redis.from_url(url)
        self.r = client
        self.ttl = int(ttl)
        self.lock_timeout = lock_timeout
        self.f = _Sealer(AESGCM(hashlib.sha256(b"opami-litellm-cache:" + secret).digest()))

    @asynccontextmanager
    async def lock(self, conv):
        lock = self.r.lock(f"opami:{conv}:lock", timeout=self.lock_timeout, blocking_timeout=self.lock_timeout)
        if not await lock.acquire():
            raise LockTimeout(conv)
        try:
            yield
        finally:
            try:
                await lock.release()
            except Exception as e:  # the lock expired or was lost: say so, and keep the real error, if any
                log.warning("Opami Protect: a Redis lock was lost before release (%s)", type(e).__name__)

    async def load(self, conv):
        raw = await self.r.getex(f"opami:{conv}:s", ex=self.ttl)
        return json.loads(self.f.decrypt(raw)) if raw else None

    async def save(self, conv, state):
        await self.r.set(f"opami:{conv}:s", self.f.encrypt(json.dumps(state).encode()), ex=self.ttl)


# ---------------- the LiteLLM guardrail ----------------

try:
    from litellm.exceptions import GuardrailRaisedException
    from litellm.integrations.custom_guardrail import CustomGuardrail
    from litellm.types.guardrails import GuardrailEventHooks
except ImportError:  # the label logic above can be used and tested without LiteLLM
    CustomGuardrail = object
    GuardrailRaisedException = None
    GuardrailEventHooks = None

# Where LiteLLM writes the key of the caller: `metadata` on chat completions, `litellm_metadata` on other
# routes, under these names. A request can carry fields of the same names itself, so the plugin reads both
# dicts and takes every value found into the identity: a forged value only gives the caller an identity of
# its own, never one it shares with somebody else.
OWNER_FIELDS = ("user_api_key_hash", "user_api_key_token", "user_api_key", "user_api_key_api_key")
END_USER_FIELDS = ("user_api_key_end_user_id", "user_api_key_user_id")
SESSION_FIELDS = ("litellm_session_id", "session_id", "opami_conversation_id")
# streamed strings of the Responses API: event name -> the field that holds the whole string in its done event
STREAMED = {"output_text": "text", "function_call_arguments": "arguments", "reasoning_summary_text": "text",
            "reasoning_text": "text", "refusal": "refusal"}
EVENT_RX = re.compile(r"response\.(\w+)\.(delta|done)")
ENDS = ("response.completed", "response.incomplete", "response.failed")
CALL_TTL, MAX_CALLS = 300, 10_000

_deadline = contextvars.ContextVar("opami_deadline", default=None)


class _Ident:
    """Who is calling: the LiteLLM key (owner) and the end user, if the application names one."""

    def __init__(self, owner, who, known):
        self.owner, self.who, self.known = owner, who, known


class OpamiProtect(CustomGuardrail):
    # for routes whose streams LiteLLM passes to apply_guardrail (not chat and Responses: see the
    # streaming hook below); lets it apply the restored text to a streamed answer
    streaming_transform_mode = "incremental_diff"

    def __init__(self, api_key=None, api_base=None, **kwargs):
        env = os.environ.get
        self.api_key = api_key or env("OPAMI_API_KEY")
        if not self.api_key:
            raise ValueError("Opami Protect: set OPAMI_API_KEY or api_key in the guardrail config")
        self.api_base = (api_base or env("OPAMI_BASE_URL") or DEFAULT_API_BASE).rstrip("/")
        self.model = kwargs.pop("opami_model", None) or env("OPAMI_MODEL") or DEFAULT_MODEL
        exclude = kwargs.pop("exclude", None) or env("OPAMI_EXCLUDE")
        self.exclude = [x.strip() for x in exclude.split(",") if x.strip()] if isinstance(exclude, str) else exclude
        ttl = float(kwargs.pop("conversation_ttl_seconds", None) or env("OPAMI_CONVERSATION_TTL") or 3600)
        # the longest time the calls to the API of one request may take, all of them together
        self.deadline = float(kwargs.pop("deadline_seconds", None) or env("OPAMI_DEADLINE") or 100)
        redis_url = kwargs.pop("redis_url", None) or env("OPAMI_REDIS_URL")
        self.secret = self.api_key.encode()
        self.store = (RedisStore(redis_url, ttl, self.secret, lock_timeout=self.deadline + 30) if redis_url
                      else MemoryStore(ttl))
        self.http = httpx.AsyncClient(timeout=60)
        # the API runs a few detections per account at a time; one conversation's calls stay in order
        self.in_flight = asyncio.Semaphore(int(env("OPAMI_CONCURRENCY") or 4))
        # files and images are not text: the plugin cannot mask them. "allow" lets them through as they
        # are, "block" refuses the request.
        self.attachments = (kwargs.pop("attachments", None) or env("OPAMI_ATTACHMENTS") or "allow").lower()
        if self.attachments not in ("allow", "block"):
            raise ValueError("Opami Protect: OPAMI_ATTACHMENTS must be allow or block")
        self.pending = OrderedDict()  # (LiteLLM call id, caller) -> what this call needs again when its answer comes
        self.anon = os.urandom(16).hex()  # keeps callers with no key apart from every other process's
        self.warned = False
        if GuardrailEventHooks is not None:
            kwargs.setdefault("supported_event_hooks", [GuardrailEventHooks.pre_call, GuardrailEventHooks.post_call])
        super().__init__(**kwargs)

    # -- helpers

    def _refuse(self, reason):
        msg = f"Opami Protect: {reason}; the request was not sent"
        if GuardrailRaisedException is None:
            return RuntimeError(msg)
        return GuardrailRaisedException(guardrail_name=getattr(self, "guardrail_name", "opami-protect"), message=msg)

    def _key(self, *parts):
        return hmac.new(self.secret, "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()[:40]

    def _identity(self, request_data):
        dicts = [d for d in (request_data.get("metadata"), request_data.get("litellm_metadata")) if isinstance(d, dict)]
        pick = lambda names: "\x1e".join(sorted({f"{n}={d[n]}" for d in dicts for n in names if d.get(n)}))
        owner, who = pick(OWNER_FIELDS), pick(END_USER_FIELDS)
        if not owner:
            if not self.warned:
                self.warned = True
                log.warning("Opami Protect: no LiteLLM key was found on a request. Its conversation is kept apart "
                            "from every other process's, and a conversation is found only by its exact history.")
            owner = "anon:" + self.anon
        return _Ident(owner, who, not owner.startswith("anon:"))

    def _session(self, request_data):
        dicts = [request_data] + [d for d in (request_data.get("metadata"), request_data.get("litellm_metadata")) if isinstance(d, dict)]
        return next((str(d[n]) for n in SESSION_FIELDS for d in dicts if d.get(n)), None)

    def _tag(self, ident):
        return self._key("i", ident.owner, ident.who)

    def _mine(self, record, ident):
        """`record` when this caller wrote it."""
        return record if record and record.get("o") == self._tag(ident) else None

    def _response_key(self, ident, response_id):
        """Key of a Responses API id. The id is a handle LiteLLM issues to the caller who made the call, and
        the key holds the LiteLLM key and the end user too: anybody else who sends this id finds nothing."""
        try:  # the client's id is an encryption of the id the response had; every encryption maps back to it
            from litellm.proxy.hooks.responses_id_security import decrypted_response_id
            response_id = decrypted_response_id(response_id)
        except Exception:
            pass
        return self._key("r", ident.owner, ident.who, str(response_id))

    def _fp(self, text):
        return self._key("m", text)

    @asynccontextmanager
    async def _locked(self, key):
        try:
            async with self.store.lock(key):
                yield
        except LockTimeout:
            raise self._refuse("the conversation is busy")

    # What a call needs again when its answer comes is kept here, under LiteLLM's call id and the caller,
    # for a few minutes. It is never read from the request's metadata, which the client can write to.

    def _call_key(self, request_data, ident):
        return str(request_data.get("litellm_call_id") or id(request_data)), self._tag(ident)

    def _put_call(self, request_data, ident, state):
        now = time.monotonic()
        while self.pending and (now - next(iter(self.pending.values()))["t"] > CALL_TTL or len(self.pending) >= MAX_CALLS):
            self.pending.popitem(last=False)
        self.pending[self._call_key(request_data, ident)] = {**state, "t": now}

    def _get_call(self, request_data, ident, pop=False):
        key = self._call_key(request_data, ident)
        return self.pending.pop(key, None) if pop else self.pending.get(key)

    async def _resume(self, ident, place, pointer):
        """(key, memory) of the conversation a pointer leads to, or None. When the conversation has gone on
        past that pointer, this call is a fork: it gets a copy of the conversation as it was at the pointer."""
        conv = pointer.get("ptr")
        memory = self._mine(await self.store.load(conv), ident) if conv else None
        if not memory:
            return None
        if place in (memory.get("tip") or []):
            return conv, memory
        memory = copy.deepcopy(memory)
        entries = (memory.get("table") or {}).get("entries")
        if isinstance(entries, list) and "e" in pointer:
            memory["table"]["entries"] = entries[:pointer["e"]]
        if "m" in pointer:
            memory["msgs"] = dict(list(memory["msgs"].items())[:pointer["m"]])
        memory["tip"] = []
        return self._key("c", ident.owner, ident.who, os.urandom(8).hex()), memory

    async def _link(self, ident, key, conv, memory, same=()):
        """This call is the newest of its conversation: remember where it stands, for the next call. `key`,
        and the keys in `same`, all lead to this state; a call that starts from any other state is a fork."""
        memory["o"], memory["tip"] = self._tag(ident), [*same, key]
        await self.store.save(conv, memory)
        await self.store.save(key, {"ptr": conv, "e": len((memory.get("table") or {}).get("entries") or []),
                                    "m": len(memory["msgs"]), "o": self._tag(ident)})

    async def _link_response(self, ident, response_id, state):
        """The next request of a Responses API conversation names this answer in previous_response_id:
        let that id lead to this conversation's memory."""
        if not (ident.known and str(response_id).startswith("resp") and state):
            return
        async with self._locked(state["entry"]):
            memory = self._mine(await self.store.load(state["conv"]), ident)
            if memory:
                await self._link(ident, self._response_key(ident, response_id), state["conv"], memory, same=[state["entry"]])

    async def _remember(self, state, ident, pairs):
        """The application will send these answers back as history: remember their masked versions, also
        when they hold no label, so that the model's own answers are never sent to the API or billed.
        `pairs` is (answer as the application gets it, masked answer)."""
        async with self._locked(state["entry"]):
            memory = self._mine(await self.store.load(state["conv"]), ident)
            if memory:
                memory["msgs"].update({self._fp(r): t for r, t in pairs if isinstance(r, str) and r.strip()})
                await self.store.save(state["conv"], memory)

    def _wait(self, response, attempt):
        """Seconds to wait before the next try: the Retry-After of the API (seconds or an HTTP date), at most 5."""
        value = response.headers.get("retry-after")
        wait = None
        try:
            wait = float(value)
        except (TypeError, ValueError):
            try:
                wait = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, IndexError):
                pass
        if wait is None or wait != wait:
            wait = 0.3 * (attempt + 1)
        return min(max(wait, 0), 5)

    async def _detect(self, text, table):
        """One call: the new text and the conversation's table in, the masked text and the updated table out."""
        body = {"model": self.model, "text": text, "output": "placeholders", "labels": table or {}}
        if self.exclude:
            body["exclude"] = self.exclude
        headers = {"Authorization": f"Bearer {self.api_key}"}
        until = _deadline.get() or time.monotonic() + self.deadline

        def left():
            if until - time.monotonic() <= 0:
                raise self._refuse("the API did not answer in the time allowed for one request")
            return until - time.monotonic()

        wait = left()
        try:
            await asyncio.wait_for(self.in_flight.acquire(), wait)
        except asyncio.TimeoutError:
            raise self._refuse("the API is busy")
        try:
            for attempt in range(8):
                try:
                    r = await self.http.post(self.api_base + "/v1/detect", json=body, headers=headers, timeout=min(60, left()))
                except httpx.HTTPError as e:
                    if attempt < 2:
                        await asyncio.sleep(min(0.5, left()))
                        continue
                    raise self._refuse(f"the API could not be reached ({type(e).__name__})")
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict) or not isinstance(data.get("labels"), dict) or not isinstance(data.get("placeholder_text"), str):
                        raise self._refuse("the API did not return a label table")
                    return data
                if r.status_code == 429 or r.status_code >= 500:
                    await asyncio.sleep(min(self._wait(r, attempt), left()))
                    continue
                try:
                    code = (r.json().get("error") or {}).get("code") if "json" in r.headers.get("content-type", "") else ""
                except (ValueError, AttributeError):
                    code = ""
                raise self._refuse(f"the API answered {r.status_code} {code}".strip())
        finally:
            self.in_flight.release()
        raise self._refuse("the API is busy")

    async def _mask(self, texts, memory, shown):
        """Masked versions of `texts`: from the memory when known, from the API when new.
        `shown` collects the labels this call shows to the model (not label-like text the user typed)."""
        out = []
        for t in texts:
            if not isinstance(t, str) or not t.strip():
                out.append(t)
                continue
            fp = self._fp(t)
            if fp not in memory["msgs"]:
                pieces = []
                for piece in split_text(t):
                    if piece.strip():
                        data = await self._detect(piece, memory["table"])
                        memory["table"] = data["labels"]
                        piece = data["placeholder_text"]
                    pieces.append(piece)
                memory["msgs"][fp] = "".join(pieces)
            masked = memory["msgs"][fp]
            shown.update(set(LABEL_RX.findall(masked)) - set(LABEL_RX.findall(t)))
            out.append(masked)
        return out

    @staticmethod
    def _args(tool_call):
        fn = tool_call.get("function") if isinstance(tool_call, dict) else getattr(tool_call, "function", None)
        if fn is None:
            return None, None
        return fn, (fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", None))

    @staticmethod
    def _set_args(fn, value):
        if isinstance(fn, dict):
            fn["arguments"] = value
        else:
            fn.arguments = value

    async def _each_string(self, value, fn):
        """`value` (parsed JSON) with `fn` applied to every string in it, keys included."""
        if isinstance(value, str):
            return await fn(value)
        if isinstance(value, list):
            return [await self._each_string(v, fn) for v in value]
        if isinstance(value, dict):
            return {await fn(k): await self._each_string(v, fn) for k, v in value.items()}
        return value

    async def _tool_calls(self, inputs, fn, plain=None):
        """Applies `fn` to the strings inside every tool call's arguments, keeping valid JSON. Arguments that
        are not JSON go through `plain` (default `fn`) as one text: they are never left alone."""
        for tc in inputs.get("tool_calls") or []:
            f, args = self._args(tc)
            if not isinstance(args, str) or not args.strip():
                continue
            try:
                parsed = json.loads(args)
            except ValueError:
                self._set_args(f, await (plain or fn)(args))
                continue
            self._set_args(f, json.dumps(await self._each_string(parsed, fn), ensure_ascii=False))

    @staticmethod
    def _stream_finished(request_data):
        for chunk in reversed(request_data.get("responses") or []):
            for choice in getattr(chunk, "choices", None) or []:
                if getattr(choice, "finish_reason", None) is not None:
                    return True
        return False

    # -- the hook LiteLLM calls, before the model call and on the answer

    async def apply_guardrail(self, inputs, request_data, input_type, logging_obj=None):
        # first of all, also for a request with no text at all
        if input_type == "request" and self.attachments == "block" and (inputs.get("images") or _has_attachment(request_data)):
            raise self._refuse("the request carries a file or an image, and this gateway is set to refuse them")
        texts = inputs.get("texts") or []
        ident = self._identity(request_data)
        if input_type != "request":
            await self._link_response(ident, getattr(request_data.get("response"), "id", None), self._get_call(request_data, ident))
        if not texts and not inputs.get("tool_calls"):
            return inputs

        if input_type == "request":
            # a caller whose key is unknown is found by its exact history only: a session id or a response
            # id it names could be somebody else's
            named = self._session(request_data) if ident.known else None
            prev = request_data.get("previous_response_id")
            prev = prev if isinstance(prev, str) and prev and ident.known and not named else None
            hist = [t if isinstance(t, str) else repr(t) for t in texts]
            if named:
                entry, places = self._key("s", ident.owner, ident.who, named), []
            elif prev:  # the request holds only the new turn: the memory is found by the response it continues
                where = self._response_key(ident, prev)
                entry, places = self._key("p", where, json.dumps(hist, ensure_ascii=False)), [where]
            else:  # the memory is found by the conversation's own history, which this call starts with
                chain = lambda n: self._key("h", ident.owner, ident.who, json.dumps(hist[:n], ensure_ascii=False))
                entry = chain(len(hist))
                # this very call again, else the previous call (one to a few messages shorter)
                places = [entry] + [chain(n) for n in range(len(hist) - 1, max(len(hist) - 8, 0), -1)]
            async with self._locked(entry):
                conv = memory = None
                if named:
                    conv, memory = entry, self._mine(await self.store.load(entry), ident)
                for place in places:
                    pointer = self._mine(await self.store.load(place), ident)
                    got = await self._resume(ident, place, pointer) if pointer else None
                    if got:
                        conv, memory = got
                        break
                if memory is None:
                    memory = {"table": {}, "msgs": {}}
                    conv = entry if named else self._key("c", ident.owner, ident.who, os.urandom(8).hex())
                shown = set()
                if prev:
                    # the provider replays the conversation it holds: its labels are shown to the model too
                    shown.update(e["placeholder"] for e in (memory["table"] or {}).get("entries") or [])
                token = _deadline.set(time.monotonic() + self.deadline)
                try:
                    async def mask_one(s):
                        return (await self._mask([s], memory, shown))[0] if len(s) > 2 else s

                    if texts:
                        inputs["texts"] = await self._mask(texts, memory, shown)
                    await self._tool_calls(inputs, mask_one)
                finally:
                    _deadline.reset(token)
                if named:
                    memory["o"] = self._tag(ident)
                    await self.store.save(conv, memory)
                else:
                    await self._link(ident, entry, conv, memory)
            self._put_call(request_data, ident, {"entry": entry, "conv": conv, "shown": sorted(shown)})
            return inputs

        stream = request_data.get("stream") is True
        state = self._get_call(request_data, ident, pop=not stream)
        memory = self._mine(await self.store.load(state["conv"]), ident) if state else None
        if not memory:
            return inputs
        # only labels this very call showed to the model are put back: a label from elsewhere, or
        # one the user typed, stays as it is
        values = {k: v for k, v in values_of(memory["table"]).items() if k in set(state["shown"])}
        escaped = _escaped(values)

        async def restore_one(s):
            return restore(s, values)

        restored = [restore(t, values) if isinstance(t, str) else t for t in texts]
        async def restore_plain(s):
            return restore(s, escaped)

        await self._tool_calls(inputs, restore_one, plain=restore_plain)
        if texts:
            inputs["texts"] = restored
        if stream:
            inputs["stream_holdback_chars"] = [holdback(t) if isinstance(t, str) else 0 for t in restored]
        if not stream or self._stream_finished(request_data):
            await self._remember(state, ident, zip(restored, texts))
        return inputs

    # -- the checks LiteLLM makes for every request, also one with no text

    async def async_scan_request_attachments(self, data, call_type=None, **kwargs):
        """LiteLLM calls this before the model for every request, while apply_guardrail is not called for
        a request without text (an image alone)."""
        if self.attachments == "block" and _has_attachment(data):
            raise self._refuse("the request carries a file or an image, and this gateway is set to refuse them")

    # -- streams of chat completions and of the Responses API

    @staticmethod
    def _tail_chunk(chunk, idx, tool_index, tail):
        """A copy of `chunk` that carries only `tail`, the held end of one string of choice `idx`."""
        c = copy.deepcopy(chunk)
        c.choices = [ch for ch in c.choices if (getattr(ch, "index", 0) or 0) == idx][:1]
        ch = c.choices[0]
        ch.finish_reason = None
        if tool_index is None:
            ch.delta.content, ch.delta.tool_calls = tail, None
        else:
            calls = [tc for tc in ch.delta.tool_calls or [] if tc.index == tool_index][:1]
            calls[0].id, calls[0].function.name, calls[0].function.arguments = None, None, tail
            ch.delta.content, ch.delta.tool_calls = None, calls
        return c

    @staticmethod
    def _tail_event(event, tail):
        released = copy.deepcopy(event)
        _set(released, "delta", tail)
        return released

    def _release(self, streams, only=lambda key: True):
        """The chunks or events that carry what streams still hold back, and nothing else."""
        out = []
        for key, s in streams.items():
            if s.held and s.template is not None and only(key):
                tail = s.flush()
                out.append(self._tail_chunk(s.template, key[1], key[2] if key[0] == "c" else None, tail)
                           if key[0] in ("t", "c") else self._tail_event(s.template, tail))
        return out

    def _restore_chat_chunk(self, chunk, streams, values):
        before = []
        for choice in getattr(chunk, "choices", None) or []:
            delta, idx = getattr(choice, "delta", None), getattr(choice, "index", 0) or 0
            if delta is None:
                continue
            if isinstance(getattr(delta, "content", None), str) and delta.content:
                s = streams.setdefault(("t", idx), _Stream(values))
                s.template, delta.content = chunk, s.feed(delta.content)
            for tc in getattr(delta, "tool_calls", None) or []:
                fn = getattr(tc, "function", None)
                if isinstance(getattr(fn, "arguments", None), str) and fn.arguments:
                    s = streams.setdefault(("c", idx, tc.index), _Stream(values, True))
                    s.template, fn.arguments = chunk, s.feed(fn.arguments)
            if getattr(choice, "finish_reason", None) is not None:
                before += self._release(streams, lambda key, idx=idx: key[1] == idx)
        return before + [chunk]

    def _restore_event(self, event, streams, values):
        """Events of a Responses API stream. A delta is restored with a holdback, per output item and part.
        What is held back for an item is released by that item's own done event, or at the end of the
        response. An event that carries a whole text or whole arguments is restored at once."""
        kind = str(getattr(_get(event, "type"), "value", _get(event, "type")))
        m = EVENT_RX.fullmatch(kind)
        base = m.group(1) if m and m.group(1) in STREAMED else None
        key = (base, _get(event, "item_id"), _get(event, "content_index"), _get(event, "summary_index"))
        if base and m.group(2) == "delta" and isinstance(_get(event, "delta"), str):
            s = streams.setdefault(key, _Stream(values, base == "function_call_arguments"))
            s.template = event
            _set(event, "delta", s.feed(_get(event, "delta")))
            return [event]
        as_json = _escaped(values)
        item_id = _get(_get(event, "item"), "id")
        if base:
            out = self._release(streams, lambda k: k == key)
            field = STREAMED[base]
            if isinstance(_get(event, field), str):
                _set(event, field, restore(_get(event, field), as_json if base == "function_call_arguments" else values))
        elif kind == "response.output_item.done" and item_id is not None:
            out = self._release(streams, lambda k: k[1] == item_id)
        elif kind in ENDS:
            out = self._release(streams, lambda k: True)
        else:
            out = []
        if not base:
            for item in (_get(event, "item"), _get(event, "part"), *(_get(_get(event, "response"), "output") or [])):
                self._restore_item(item, values, as_json)
        return out + [event]

    @staticmethod
    def _restore_item(item, values, as_json):
        """An output item, or a part, of the Responses API with its whole text or arguments."""
        if item is None:
            return
        if isinstance(_get(item, "text"), str):
            _set(item, "text", restore(_get(item, "text"), values))
        if isinstance(_get(item, "arguments"), str):
            _set(item, "arguments", restore(_get(item, "arguments"), as_json))
        for part in [*(_get(item, "content") or []), *(_get(item, "summary") or [])]:
            if isinstance(_get(part, "text"), str):
                _set(part, "text", restore(_get(part, "text"), values))

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        """LiteLLM passes every streamed answer of a chat completion or a Responses call through here. For
        these LiteLLM's own stream handling for guardrails restores neither tool-call arguments nor Responses
        text. What is held back is released when the stream ends, also when it ends with an error."""
        ident = self._identity(request_data)
        state = self._get_call(request_data, ident)
        memory = self._mine(await self.store.load(state["conv"]), ident) if state else None
        values = {k: v for k, v in values_of(memory["table"]).items() if k in set(state["shown"])} if memory else {}
        streams, linked, finished = {}, False, False
        try:
            try:
                async for item in response:
                    rid = _get(_get(item, "response"), "id")
                    if rid and not linked:  # the first event of a Responses stream names the response
                        linked = True
                        await self._link_response(ident, rid, state)
                    if getattr(item, "choices", None) is not None:
                        items = self._restore_chat_chunk(item, streams, values)
                    elif str(getattr(_get(item, "type"), "value", _get(item, "type"))).startswith("response."):
                        items = self._restore_event(item, streams, values)
                    else:
                        items = [item]
                    for out in items:
                        yield out
            except Exception:
                for out in self._release(streams):
                    yield out
                raise
            for out in self._release(streams):  # a stream that ended without a finish: nothing is lost
                yield out
            finished = True
        finally:
            self._get_call(request_data, ident, pop=True)
        if finished and memory:
            await self._remember(state, ident, [(s.out, s.raw) for k, s in streams.items() if k[0] in ("t", "output_text")])
            try:  # the guardrail's own log entry for this call, which LiteLLM writes for the calls it handles itself
                self.add_standard_logging_guardrail_information_to_request_data(
                    guardrail_json_response={"streamed": True}, request_data=request_data, guardrail_status="success",
                    event_type=GuardrailEventHooks.post_call, guardrail_provider="opami-protect")
            except Exception:
                pass

