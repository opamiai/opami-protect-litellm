"""
Opami Protect plugin for the LiteLLM gateway.

What it does, per conversation:
- before the model call, replaces private details with labels such as [PERSON_1], keeping the
  same label for the same person, company or project from the first message to the last;
- after the model call, puts the real values back in the answer, streamed or not;
- sends to the Opami Protect API only the text it has not seen before, together with the
  conversation's label table; the API names the labels and returns the updated table.

The label table and the cache of masked messages stay in this gateway: in memory, or in your Redis
(encrypted) when OPAMI_REDIS_URL is set. The Opami Protect API keeps no text; it logs request facts.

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
OPAMI_DEADLINE (seconds all the API calls of one request may take together, default 30),
OPAMI_CONNECT_TIMEOUT (seconds to open a connection to the API, default 3), OPAMI_BREAKER (on or off: stop calling
a dead API for a while, default on), OPAMI_ON_ERROR (block, the default, or allow: what protect mode does when the
API cannot be reached; allow sends the request to the model unmasked), OPAMI_ALLOW_MAX_SECONDS (300),
OPAMI_MODE (protect, the default, or monitor: detect and count, send the original text on),
OPAMI_MONITOR_ON_ERROR (allow, the default, or block: what monitor mode does when Opami Protect fails),
OPAMI_ATTACHMENTS (allow or block: what to do with files and images, which cannot be masked),
OPAMI_HIDE_SYSTEM_VALUES (on or off, default off: a value that stands only in the system or developer prompt stays a label).
"""
__version__ = "0.2.3"

import argparse
import asyncio
import contextvars
import copy
import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import sys
import time
import weakref
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("opami_guardrail")
USER_AGENT = f"opami-protect-litellm/{__version__}"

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


def caller_texts(request_data):
    """The texts of a request the caller can see, in order, as two lists: what user messages say, and the rest
    (assistant and tool texts, tool results inside a user message included). Not the system or developer prompt
    (also not `system` of Anthropic or `instructions` of Responses, which are never read here)."""
    typed, other = [], []

    def walk(value, into):
        if isinstance(value, str):
            into.append(value)
        elif isinstance(value, list):
            for v in value:
                walk(v, into)
        elif isinstance(value, dict):
            kind = str(value.get("type"))
            into = other if kind.endswith(("tool_result", "tool_use", "_output", "_call")) else into
            for v in value.values():
                walk(v, into)

    for field in ("messages", "input", "prompt"):
        items = request_data.get(field)
        for m in items if isinstance(items, list) else [items]:
            if isinstance(m, str):
                typed.append(m)
            elif isinstance(m, dict) and m.get("role") not in ("system", "developer"):
                kind = str(m.get("type"))
                # an item of Responses with no role is the user's input, unless it is a call, its result or reasoning
                mine = m.get("role") == "user" or (m.get("role") is None and kind in ("None", "message", "input_text"))
                for name in ("content", "output", "arguments", "text", "tool_calls", "function_call"):
                    walk(m.get(name), typed if mine else other)
    return typed, other


# scripts written without spaces between words: Thai, Japanese kana, Chinese characters
UNSPACED = "\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff"
# a word character that runs on from a spelling: any, except of those scripts
JOINED = rf"[^\W{UNSPACED}]"


def note_spellings(table, texts, seen):
    """Adds to `seen` (label -> spelling) the first spelling of each label that stands in `texts`, as whole words.
    In a script written without spaces, and next to one, no space is needed around it."""
    labels = {}
    for e in (table or {}).get("entries") or []:
        labels.setdefault(e["text"], e["placeholder"])
    if not labels:
        return

    # longest first, so that "Ana" is not found inside "Ana Silva"; grouped by first character, and the two
    # checks around the whole group: inside every name they made the search many times slower
    groups = {}
    for name in sorted(labels, key=len, reverse=True):
        groups.setdefault(name[0], []).append(re.escape(name[1:]))
    names = "|".join(f"{re.escape(c)}(?:{'|'.join(rest)})" for c, rest in groups.items())
    first = "".join(map(re.escape, groups))
    rx = re.compile(f"(?=[{first}])(?:(?<!{JOINED})|(?=[{UNSPACED}]))(?:{names})(?:(?!{JOINED})|(?<=[{UNSPACED}]))")
    for text in texts:
        for found in rx.findall(text):
            seen.setdefault(labels[found], found)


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


# Responses input items left as they are: messages (LiteLLM reads their text), signed or encrypted reasoning,
# references and tool definitions. Every other item is a tool call, a tool output or a type we do not know.
_DATA_URL_RX = re.compile(r"data:(image|audio|video|application)/[\w.+-]+(;[\w.+=-]+)*;base64,[A-Za-z0-9+/=_-]{32,}\Z")
_ID_RX = re.compile(r"[a-z]+(_[a-z]+)*[_-][A-Za-z0-9]{8,}\Z")
_WORD_RX = re.compile(r"[a-z][a-z0-9_]{1,40}\Z")
_FREE = ("arguments", "attributes", "error", "env", "input")
_FILE_PARTS = ("input_image", "input_file", "computer_screenshot", "image")
_LEFT_ITEMS = ("message", "reasoning", "compaction", "item_reference", "additional_tools", "configuration_update", "mcp_list_tools")
# Never masked, at the top of such an item: what the protocol matches on
_ITEM_KEYS = ("call_id", "name", "status", "role", "server_label", "approval_request_id", "container_id")
# Never masked, at any depth: kinds, ids, signed or binary content and tool definitions
_OPAQUE_KEYS = ("type", "id", "encrypted_content", "signature", "tools", "image_url", "file_id", "file_data", "file_url", "detail")


def _unread(request_data):
    """Text the model gets that LiteLLM may hand to no guardrail, as (holder, key, is_arguments): text documents and
    search results, and every string of a tool call or tool output in a history."""
    found = []

    def add(holder, key, arguments=False):
        value = holder.get(key) if isinstance(holder, dict) else holder[key]
        if isinstance(value, str) and (len(value) > 2 or not value.isascii()) and not _DATA_URL_RX.match(value):
            found.append((holder, key, arguments))

    def every(holder, keep=None, free=False):
        top, part = keep is not None, isinstance(holder, dict) and holder.get("type") in _FILE_PARTS
        for key, value in holder.items() if isinstance(holder, dict) else enumerate(holder):
            if top and (key in keep or key in _OPAQUE_KEYS):
                continue
            if not top and not free and isinstance(value, str) and (
                    part and key in _OPAQUE_KEYS or key == "type" and _WORD_RX.match(value)
                    or key in ("id", "file_id", "container_id") and _ID_RX.match(value)):
                continue
            if isinstance(value, (dict, list)):
                every(value, free=free or key in _FREE)
            else:
                add(holder, key, key == "arguments")

    def blocks(content, depth=0, inside=False):
        for block in content if isinstance(content, list) and depth < 12 else []:
            if not isinstance(block, dict):
                continue
            kind, source = block.get("type"), block.get("source")
            if kind == "text" and inside:  # LiteLLM reads the other text blocks
                add(block, "text")
            elif kind == "tool_result":
                blocks(block.get("content"), depth + 1)
            elif kind in ("document", "search_result"):
                add(block, "title")
                add(block, "context")
                if kind == "search_result":
                    add(block, "source")
                    blocks(block.get("content"), depth + 1, True)
                elif isinstance(source, dict) and source.get("type") == "text":
                    add(source, "data")
                elif isinstance(source, dict) and source.get("type") == "content":
                    add(source, "content")
                    blocks(source.get("content"), depth + 1, True)

    for name in ("messages", "input"):
        items = request_data.get(name)
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if name == "input" and kind not in _LEFT_ITEMS and not (kind is None and "role" in item):
                # an image a tool made is its `result`
                every(item, _ITEM_KEYS + (("result",) if kind == "image_generation_call" else ()))
                continue
            blocks(item.get("content"))
            calls = item.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:  # LiteLLM reads function calls only
                if isinstance(call, dict) and (isinstance(call.get("custom"), dict) or call.get("type") not in (None, "function")):
                    every(call["custom"] if isinstance(call.get("custom"), dict) else call, _ITEM_KEYS)
    return found


def _names_only(fallbacks):
    """Whether a request's own fallbacks name models and nothing else."""
    return fallbacks is None or isinstance(fallbacks, list) and all(
        isinstance(f, str) or isinstance(f, dict) and list(f) == ["model"] and isinstance(f["model"], str) for f in fallbacks)


def _has_message_text(request_data):
    """Whether LiteLLM surely finds text in this request, and so calls apply_guardrail. When not sure: no."""
    def text(content):
        if isinstance(content, str):
            return bool(content)
        return isinstance(content, list) and any(_get(p, "type") in ("text", "input_text", "output_text") and _get(p, "text")
                                                 for p in content)

    if (request_data.get("messages") is None) == (request_data.get("input") is None):
        return False
    if isinstance(request_data.get("input"), str):
        return bool(request_data["input"])
    items = [i for name in ("messages", "input") if isinstance(request_data.get(name), list)
             for i in request_data[name] if isinstance(i, dict)]
    return any(i.get("role") in ("user", "assistant") and text(i.get("content"))
               or i.get("type") == "function_call_output" and text(i.get("output")) for i in items)


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _set(obj, name, value):
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def _text_block(text):
    """A text block of an MCP tool result."""
    try:
        from mcp.types import TextContent
        return TextContent(type="text", text=text)
    except Exception:
        return {"type": "text", "text": text}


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


SSE_END = re.compile(rb"\r?\n\r?\n")
SSE_DELTAS = {"text_delta": ("text", False), "input_json_delta": ("partial_json", True)}


def _sse_frame(data):
    return f"event: {data.get('type')}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class _SSE:
    """An Anthropic Messages stream (/v1/messages), which reaches the plugin as raw server-sent event bytes in
    transport reads that can cut a frame, a label or a character anywhere. Whole frames are rebuilt; the text
    and the tool input of each content block are restored with a holdback, and what a block holds back is
    released just before that block's content_block_stop. Thinking is signed by the provider and goes back to
    it in the next request as it is: it is never changed. A frame that is not one JSON event passes unchanged."""

    def __init__(self, values):
        self.values, self.buf, self.streams = values, b"", {}

    def feed(self, item):
        self.buf += item if isinstance(item, bytes) else item.encode()
        out = []
        while m := SSE_END.search(self.buf):
            frame, self.buf = self.buf[:m.end()], self.buf[m.end():]
            out += self._frame(frame)
        return out

    def end(self):
        """What is still held, then an unfinished frame as it came: the stream ended or failed."""
        out = self._release(lambda idx: True)
        if self.buf:
            out.append(self.buf)
            self.buf = b""
        return out

    def _release(self, which):
        out = []
        for (idx, as_json), s in self.streams.items():
            if s.held and which(idx):
                kind = "input_json_delta" if as_json else "text_delta"
                out.append(_sse_frame({"type": "content_block_delta", "index": idx,
                                       "delta": {"type": kind, SSE_DELTAS[kind][0]: s.flush()}}))
        return out

    def _frame(self, frame):
        try:
            data = [line[5:].lstrip(" ") for line in frame.decode("utf-8").splitlines() if line.startswith("data:")]
            event = json.loads(data[0]) if len(data) == 1 else None
        except ValueError:
            event = None
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "content_block_delta" and isinstance(event.get("delta"), dict):
            delta, idx = event["delta"], event.get("index")
            field, as_json = SSE_DELTAS.get(delta.get("type"), (None, False))
            if field and isinstance(delta.get(field), str):
                s = self.streams.setdefault((idx, as_json), _Stream(self.values, as_json))
                delta[field] = s.feed(delta[field])
                return [_sse_frame(event)] if delta[field] else []
        elif kind == "content_block_start" and isinstance(event.get("content_block"), dict):
            block = event["content_block"]
            if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"]:
                block["text"] = restore(block["text"], self.values)
                return [_sse_frame(event)]
            if block.get("type") == "tool_use" and block.get("input"):
                block["input"] = json.loads(restore(json.dumps(block["input"], ensure_ascii=False), _escaped(self.values)))
                return [_sse_frame(event)]
        elif kind == "content_block_stop":
            return self._release(lambda idx: idx == event.get("index")) + [frame]
        elif kind in ("message_stop", "error"):
            return self._release(lambda idx: True) + [frame]
        return [frame]

    def said(self):
        """The text of each text block, restored and as the model wrote it."""
        return [(s.out, s.raw) for (idx, as_json), s in self.streams.items() if not as_json]


# ---------------- counters ----------------

STATS_DAYS = 100  # how long the daily counters are kept
STATS_FLUSH, STATS_TIMEOUT, STATS_ROWS = 5, 3, 500  # seconds between writes, seconds one write may take, rows per day
ROW_SEP = "\x1f"
CONTROL_RX = re.compile(r"[\x00-\x1f\x7f]")


def new_tally():
    """What one call adds to the counters. Numbers only: never a value, never a piece of text."""
    return {"requests": 0, "flagged": 0, "detections": 0, "chars": 0, "private_chars": 0, "refused": 0, "errors": 0, "failed_open": 0, "types": {}}


def merge_rows(rows, inc):
    """Adds the counters in `inc` ({row: tally}) to `rows`."""
    for row, t in inc.items():
        mine = rows.setdefault(row, new_tally())
        for k, v in t.items():
            if k == "types":
                for ty, n in v.items():
                    mine["types"][ty] = mine["types"].get(ty, 0) + n
            else:
                mine[k] = mine.get(k, 0) + v
    return rows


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
        self.stats = {}  # UTC day -> {row: counters}; the counters of the last STATS_DAYS days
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

    async def stats_add(self, day, inc):
        merge_rows(self.stats.setdefault(day, {}), inc)
        for old in sorted(self.stats)[:-STATS_DAYS]:
            del self.stats[old]

    async def stats_read(self, days):
        return {d: self.stats[d] for d in days if d in self.stats}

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

    def __init__(self, url, ttl, secret, lock_timeout=130, client=None, refuse=None):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if client is None:
            import redis.asyncio as redis
            client = redis.from_url(url)
        self.r = client
        self.error = refuse or (lambda reason: RuntimeError(f"Opami Protect: {reason}"))
        self.ttl = int(ttl)
        self.lock_timeout = lock_timeout
        self.f = _Sealer(AESGCM(hashlib.sha256(b"opami-litellm-cache:" + secret).digest()))
        self.mac = hashlib.sha256(b"opami-litellm-stats:" + secret).digest()

    async def _call(self, command):
        """What Redis or its library says can quote the address, password included: only the error's type goes on."""
        try:
            return await command
        except Exception as e:
            raise self.error(f"Redis cannot be used ({type(e).__name__})") from None

    @asynccontextmanager
    async def lock(self, conv):
        lock = self.r.lock(f"opami:{conv}:lock", timeout=self.lock_timeout, blocking_timeout=self.lock_timeout)
        if not await self._call(lock.acquire()):
            raise LockTimeout(conv)
        try:
            yield
        finally:
            try:
                await lock.release()
            except Exception as e:  # the lock expired or was lost: say so, and keep the real error, if any
                log.warning("Opami Protect: a Redis lock was lost before release (%s)", type(e).__name__)

    async def load(self, conv):
        raw = await self._call(self.r.getex(f"opami:{conv}:s", ex=self.ttl))
        return json.loads(self.f.decrypt(raw)) if raw else None

    async def save(self, conv, state):
        await self._call(self.r.set(f"opami:{conv}:s", self.f.encrypt(json.dumps(state).encode()), ex=self.ttl))

    async def stats_add(self, day, inc):
        """One hash per day, each number its own field, added with HINCRBY: no read, no lock, and the workers of a
        gateway add to the same counters without waiting for each other. The name of a row is stored encrypted, once."""
        names, counts, ttl = f"opami:statsrows:{day}", f"opami:stats:{day}", (STATS_DAYS + 1) * 86400
        pipe = self.r.pipeline(transaction=False)
        for row, tally in inc.items():
            fp = hmac.new(self.mac, row.encode(), hashlib.sha256).hexdigest()[:16]
            pipe.hsetnx(names, fp, self.f.encrypt(row.encode()))
            for field, value in tally.items():
                if field == "types":
                    for kind, n in value.items():
                        if n:
                            pipe.hincrby(counts, f"{fp}:t:{kind}", n)
                elif value:
                    pipe.hincrby(counts, f"{fp}:{field}", value)
        pipe.expire(names, ttl)
        pipe.expire(counts, ttl)
        await pipe.execute()

    async def stats_read(self, days):
        out = {}
        for day in days:
            names = await self._call(self.r.hgetall(f"opami:statsrows:{day}"))
            counts = await self._call(self.r.hgetall(f"opami:stats:{day}"))
            rows = {}
            for fp, sealed in names.items():
                rows[(fp.decode() if isinstance(fp, bytes) else fp)] = [self.f.decrypt(sealed).decode(), new_tally()]
            for field, value in counts.items():
                field = field.decode() if isinstance(field, bytes) else field
                fp, _, rest = field.partition(":")
                if fp not in rows:
                    continue
                tally = rows[fp][1]
                if rest.startswith("t:"):
                    tally["types"][rest[2:]] = int(value)
                else:
                    tally[rest] = int(value)
            if rows:
                out[day] = {name: tally for name, tally in rows.values()}
        return out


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
ALIAS_FIELDS = ("user_api_key_alias",)
SESSION_FIELDS = ("litellm_session_id", "session_id", "opami_conversation_id")
# streamed strings of the Responses API: event name -> the field that holds the whole string in its done event
STREAMED = {"output_text": "text", "function_call_arguments": "arguments", "reasoning_summary_text": "text",
            "reasoning_text": "text", "refusal": "refusal"}
EVENT_RX = re.compile(r"response\.(\w+)\.(delta|done)")
MCP_EVENTS = ("pre_mcp_call", "post_mcp_call")
ENDS = ("response.completed", "response.incomplete", "response.failed")
CALL_TTL, MAX_CALLS, SEEN_TTL, HEALTH_TTL, HEALTH_TIMEOUT = 300, 10_000, 60, 5, 2
# ponytail: the circuit breaker opens after this many failures in a row and pauses calls for this many seconds
BREAKER_FAILURES, BREAKER_PAUSE = 5, 30
CONNECT_TIMEOUT = 3

_deadline = contextvars.ContextVar("opami_deadline", default=None)
_reach_marks = contextvars.ContextVar("opami_reach_marks", default=None)  # set once this request has counted a failure toward the breaker
_probe_owner = contextvars.ContextVar("opami_probe_owner", default=None)  # the token of the probe this request was given
_tally = contextvars.ContextVar("opami_tally", default=None)  # what the call being handled adds to the counters


class _Breaker:
    """A circuit breaker for the Opami API, one per gateway process. After `limit` failures in a row it opens: calls
    fail at once, without waiting, for `pause` seconds. Then one request is let through as the probe: only a 2xx answer
    to that request closes the breaker. If it fails the breaker opens again. A 4xx to the probe gives the probe slot up
    and changes nothing else: it is not a recovery, and it never resets the time the outage has lasted.
    Only reachability failures count (a connection that cannot be opened, a 5xx), one request at most once. A read
    timeout, a 429 and every 4xx say nothing about whether the API is reachable, so they never move the count: one
    tenant's large or malformed requests cannot open it for the others.
    ponytail: one breaker for the whole process. It is the ceiling of this design: a per-tenant breaker would stop
    one tenant's failures from affecting others, and is not worth its complexity while only reachability counts."""

    def __init__(self, on=True, limit=BREAKER_FAILURES, pause=BREAKER_PAUSE):
        self.on, self.limit, self.pause = on, limit, pause
        self.fails, self.opened, self.probe_at, self.probe_id = 0, None, None, None
        self.open_since, self.reported = None, False

    def blocked(self):
        if not self.on or self.opened is None:
            return False
        now = time.monotonic()
        since = self.opened if self.probe_at is None else max(self.opened, self.probe_at)
        if now - since >= self.pause:  # one probe at a time, a lost probe is replaced
            self.probe_at, self.probe_id = now, object()
            _probe_owner.set(self.probe_id)
            return False
        return True

    def owns_probe(self):
        return self.probe_id is not None and _probe_owner.get() is self.probe_id

    def open_for(self):
        """How many seconds the breaker has been open without a success in between."""
        return 0 if self.opened is None else time.monotonic() - self.open_since

    def ok(self):
        """A 2xx answer. It ends an outage only when it answers the probe."""
        if self.opened is None:
            self.fails = 0
        elif self.owns_probe():
            log.warning("Opami Protect: the API answers again, calls resume")
            self.fails, self.opened, self.probe_at, self.probe_id, self.open_since, self.reported = 0, None, None, None, None, False

    def release(self):
        """A 4xx to the probe: it gives the slot up, and the outage goes on as it was."""
        if self.owns_probe():
            self.probe_at, self.probe_id = None, None

    def fail(self):
        self.fails += 1
        if self.on and (self.probe_at is not None or self.fails >= self.limit):
            if self.opened is None:
                self.open_since = time.monotonic()
                log.warning("Opami Protect: %d requests in a row could not reach the API; calls are paused for %d seconds", self.fails, self.pause)
            self.opened, self.probe_at, self.probe_id = time.monotonic(), None, None


def _setting(kwargs, name, variable, default=None):
    """A setting: what config.yaml says, else the environment, else the default. Not `or`: YAML reads a bare
    off as False, which must stay what was said and not fall through to the environment."""
    value = kwargs.pop(name, None)
    return os.environ.get(variable) or default if value in (None, "") else value


def _check_redis_url(url):
    """An error in our own words for a Redis address that cannot be read: the usual cause is a special
    character in the password, and the errors of the libraries quote a part of it."""
    try:
        parts = urlsplit(url)
        parts.port  # raises when it is not a number
        readable = parts.scheme in ("redis", "rediss", "unix") and (parts.scheme == "unix" or (
            parts.netloc.count("@") < 2 and "@" not in parts.path + parts.query + parts.fragment))
    except (ValueError, TypeError, AttributeError):
        readable = False
    if not readable:
        raise ValueError("Opami Protect: OPAMI_REDIS_URL cannot be read. It starts with redis://, rediss:// or unix://, and "
                         "special characters in the user name and password are percent-encoded (/ is %2F, # is %23, ? is %3F, @ is %40)")


def _modes(value):
    """The events a `mode` names: a word, a list, or one of those per tag."""
    values = value if isinstance(value, list) else [value]
    return {str(getattr(v, "value", v)) for v in values if v is not None}


def _check_mode(mode):
    """Text is masked at pre_call and nowhere else, so a `mode` without it masks nothing and says nothing.
    None: made by your own code with no mode, which is every event."""
    if mode is None:
        return
    tags = _get(mode, "tags")
    places = [("", mode)] if tags is None else [(" in the default", _get(mode, "default")),
                                                 *((f" in the tag {tag!r}", value) for tag, value in tags.items())]
    for place, value in places:
        if "pre_call" not in _modes(value):
            raise ValueError(f"Opami Protect: `mode` has no pre_call{place}, so nothing would be masked there. Use mode: "
                             "[pre_call, post_call], with pre_mcp_call and post_mcp_call for MCP tools")


def _request_parts(request_data):
    """The request, and its `extra_body`, which LiteLLM sends to the model too."""
    extra = request_data.get("extra_body")
    return [request_data, extra] if isinstance(extra, dict) else [request_data]


def _offered_tools(request_data):
    """Every tool a request defines: in `tools`, and in the `input` items that add or replace tools."""
    found = []
    for part in _request_parts(request_data):
        found.append(part.get("tools"))
        items = part.get("input")
        for item in items if isinstance(items, list) else []:
            if _get(item, "type") == "additional_tools":
                found.append(_get(item, "tools"))
            elif _get(item, "type") == "configuration_update":
                for key in ("add", "replace"):
                    entries = _get(_get(item, "tools"), key)
                    found.append([_get(e, "definition") for e in entries] if isinstance(entries, list) else None)
    return [tool for tools in found if isinstance(tools, list) for tool in tools]


async def _proxy_runs(mcp_tools):
    """Whether LiteLLM itself would call one of these MCP tools and give the model its result."""
    from litellm.responses.mcp.litellm_proxy_mcp_handler import LiteLLM_Proxy_MCP_Handler
    return any(await LiteLLM_Proxy_MCP_Handler.routes_through_gateway(mcp_tools))


def _intercepts(module, name):
    """Whether this LiteLLM is set to run a kind of tool itself, through one of its interception callbacks."""
    try:
        logger = getattr(importlib.import_module(f"litellm.integrations.{module}.handler"), name)
    except (ImportError, AttributeError):
        return False
    import litellm
    return litellm.logging_callback_manager.callback_is_active(logger)


def _is_web_search(tool):
    from litellm.integrations.websearch_interception import tools as ws
    return isinstance(tool, dict) and (ws.is_web_search_tool(tool) or ws.is_web_search_tool_responses(tool))


def _run_by_the_proxy(request_data, tools):
    """What LiteLLM itself would run for this request, giving the model a result no guardrail sees, or None."""
    parts = _request_parts(request_data)
    asked = any(part.get("web_search_options") is not None for part in parts)
    if (asked or tools) and _intercepts("websearch_interception", "WebSearchInterceptionLogger") and (
            asked or any(map(_is_web_search, tools))):
        return "web search"
    if any(_get(t, "type") == "code_interpreter" for t in tools) and _intercepts(
            "code_interpreter_interception", "CodeInterpreterInterceptionLogger"):
        return "the code_interpreter tool"
    # LiteLLM's skills run code in a sandbox of their own
    skills = [s for part in parts for s in (_get(part.get("container"), "skills") or [])]
    if any(_get(_get(t, "function") or t, "name") == "litellm_code_execution" for t in tools) or any(
            str(_get(s, "skill_id")).startswith("litellm_skill_") for s in skills):
        return "a LiteLLM skill"
    return None


async def _unchecked_tools(request_data, mcp_results_checked):
    """Why this request would give the model text no guardrail saw, or None."""
    if not all(_names_only(part.get(name)) for part in _request_parts(request_data)
           for name in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")):
        return "the request has its own fallbacks with more than model names, and their text would go to that model unmasked"
    tools = _offered_tools(request_data)
    if any(part.get("vector_store_ids") for part in _request_parts(request_data) + tools if isinstance(part, dict)) or any(
            _get(t, "type") == "file_search" for t in tools):
        return ("the request uses file_search or vector_store_ids: what such a search finds would reach the model "
                "unmasked, and the plugin cannot check it")
    ran = _run_by_the_proxy(request_data, tools)
    if ran:
        return f"this proxy would run {ran} itself and give the model a result that cannot be checked"
    mcp = [t for t in tools if _get(t, "type") == "mcp"]
    if mcp and not mcp_results_checked and await _proxy_runs(mcp):
        return ("the request has MCP tools this proxy runs itself, and their results would not be checked: add post_mcp_call "
                "to the guardrail's `mode` (such a tool receives labels, not the real values)")
    return None


def _proxy_is_starting():
    """Whether this is LiteLLM's proxy loading its config before it serves anything."""
    frame = sys._getframe()
    while frame is not None:
        if frame.f_code.co_name == "_make_mounted_callback":  # one added over the API: stopping would leave no way to fix it
            return False
        if frame.f_code.co_name == "proxy_startup_event":
            return True
        frame = frame.f_back
    return False


class _Ident:
    """Who is calling: the LiteLLM key (owner) and the end user, if the application names one."""

    def __init__(self, owner, who, known, label=""):
        self.owner, self.who, self.known, self.label = owner, who, known, label


class OpamiProtect(CustomGuardrail):
    # for routes whose streams LiteLLM passes to apply_guardrail (not chat and Responses: see the
    # streaming hook below); lets it apply the restored text to a streamed answer
    streaming_transform_mode = "incremental_diff"

    def __init__(self, api_key=None, api_base=None, **kwargs):
        # A guardrail whose __init__ raises an Exception is skipped by LiteLLM, which then serves every request
        # without it. So a setup that is wrong never ends like that inside the proxy.
        self.broken, self.mcp_seen, self.first_pass = None, OrderedDict(), OrderedDict()
        given = dict(kwargs)
        reason, self._reading = None, "a setting"
        try:
            self._configure(api_key, api_base, kwargs)
        except Exception as e:
            if "guardrail_name" not in given:  # made by your own code, not by LiteLLM from a config: a plain error
                raise
            # the text of another library's error can hold a part of a password or a key: only its type is said
            reason = str(e) if str(e).startswith("Opami Protect") else f"Opami Protect: {self._reading} is not valid ({type(e).__name__})"
        if reason is None:
            return
        # outside the `except` block, so that no traceback carries the error that was caught
        if _proxy_is_starting():
            message = reason + ". The gateway does not start: without this guardrail, requests would reach the model unmasked."
            log.critical(message)
            raise SystemExit(message)  # not an Exception: LiteLLM does not catch it
        # the proxy is serving (a guardrail added or changed while it runs): it must not be stopped, so this
        # guardrail stays in place and refuses its requests
        self._refuse_everything(reason, given)

    def _positive(self, value):
        number = float(value)
        if not 0 < number < float("inf"):
            raise ValueError(f"Opami Protect: {self._reading} must be a number above 0")
        return number

    def _refuse_everything(self, reason, given):
        self.broken, self.monitor, self.attachments = reason, False, "block"
        self.mask_response_content = True
        log.critical("%s. This guardrail refuses every request it is asked about until its setup is fixed.", reason)
        base = {k: given[k] for k in ("guardrail_name", "event_hook", "default_on") if k in given}
        if GuardrailEventHooks is not None:
            base["supported_event_hooks"] = [getattr(GuardrailEventHooks, n) for n in ("pre_call", "post_call", "pre_mcp_call", "post_mcp_call")]
        if CustomGuardrail is object:  # without LiteLLM (tests)
            self.guardrail_name = base.get("guardrail_name")
            self.event_hook = base.get("event_hook") if "pre_call" in _modes(base.get("event_hook")) else None
            return
        try:
            _check_mode(base.get("event_hook"))
            CustomGuardrail.__init__(self, **base)
        except Exception:  # the mode itself is what is wrong: take every event
            base.pop("event_hook", None)
            CustomGuardrail.__init__(self, **base)

    def _check_set_up(self):
        if self.broken:
            raise self._refuse("this guardrail is not set up correctly (see the gateway log)")

    def _configure(self, api_key, api_base, kwargs):
        env = os.environ.get
        self._reading = "OPAMI_API_KEY"
        self.api_key = api_key or env("OPAMI_API_KEY")
        if not self.api_key:
            raise ValueError("Opami Protect: set OPAMI_API_KEY or api_key in the guardrail config")
        if not re.fullmatch(r"[!-~]+", self.api_key):  # else every call fails, with the key in the error
            raise ValueError("Opami Protect: OPAMI_API_KEY has a space, a line break or another character a key cannot have")
        self._reading = "OPAMI_BASE_URL"
        self.api_base = (api_base or env("OPAMI_BASE_URL") or DEFAULT_API_BASE).rstrip("/")
        url = httpx.URL(self.api_base)
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError("Opami Protect: OPAMI_BASE_URL must be an http:// or https:// address")
        self._reading = "OPAMI_EXCLUDE"
        self.model = kwargs.pop("opami_model", None) or env("OPAMI_MODEL") or DEFAULT_MODEL
        exclude = kwargs.pop("exclude", None) or env("OPAMI_EXCLUDE")
        self.exclude = [x.strip() for x in exclude.split(",") if x.strip()] if isinstance(exclude, str) else exclude
        self._reading = "OPAMI_CONVERSATION_TTL"
        ttl = self._positive(_setting(kwargs, "conversation_ttl_seconds", "OPAMI_CONVERSATION_TTL", 3600))
        # the longest time the calls to the API of one request may take, all of them together
        self._reading = "OPAMI_DEADLINE"
        self.deadline = self._positive(_setting(kwargs, "deadline_seconds", "OPAMI_DEADLINE", 30))
        self._reading = "OPAMI_CONNECT_TIMEOUT"
        self.connect_timeout = self._positive(_setting(kwargs, "connect_timeout", "OPAMI_CONNECT_TIMEOUT", CONNECT_TIMEOUT))
        breaker = str(_setting(kwargs, "breaker", "OPAMI_BREAKER", "on")).lower()
        if breaker not in ("on", "off", "true", "false"):  # YAML reads a bare on and off as true and false
            raise ValueError("Opami Protect: OPAMI_BREAKER must be on or off")
        breaker = "on" if breaker in ("on", "true") else "off"
        self.breaker = _Breaker(breaker == "on")
        self.health, self.health_at = True, None  # the last answer of the health request, and when it was got
        # what protect mode does when the API cannot be reached (not when it refuses: a bad key, no credit, a
        # payload it will not take). "allow" sends the request to the model unmasked. Server configuration only.
        self._reading = "OPAMI_ALLOW_MAX_SECONDS"
        self.allow_max = self._positive(_setting(kwargs, "allow_max_seconds", "OPAMI_ALLOW_MAX_SECONDS", 300))
        self.on_error = str(_setting(kwargs, "on_error", "OPAMI_ON_ERROR", "block")).lower()
        if self.on_error not in ("block", "allow"):
            raise ValueError("Opami Protect: OPAMI_ON_ERROR must be block or allow")
        if self.on_error == "allow" and breaker == "off":  # the breaker is what bounds how long allow may run
            raise ValueError("Opami Protect: OPAMI_ON_ERROR=allow needs OPAMI_BREAKER=on: the breaker times the outage that OPAMI_ALLOW_MAX_SECONDS limits")
        # "on": a value that stands only in the system or developer prompt is not put back, its label stays
        hide = str(_setting(kwargs, "hide_system_values", "OPAMI_HIDE_SYSTEM_VALUES", "off")).lower()
        if hide not in ("on", "off", "true", "false"):  # YAML reads a bare on and off as true and false
            raise ValueError("Opami Protect: OPAMI_HIDE_SYSTEM_VALUES must be on or off")
        self.hide_system_values = hide in ("on", "true")
        redis_url = kwargs.pop("redis_url", None) or env("OPAMI_REDIS_URL")
        self._reading = "OPAMI_REDIS_URL"
        if redis_url:
            _check_redis_url(redis_url)
        self.secret = self.api_key.encode()
        self.store = (RedisStore(redis_url, ttl, self.secret, lock_timeout=self.deadline + 30, refuse=self._refuse) if redis_url
                      else MemoryStore(ttl))
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=self.connect_timeout))
        self._reading = "OPAMI_CONCURRENCY"
        # the API runs a few detections per account at a time; one conversation's calls stay in order
        concurrency = int(env("OPAMI_CONCURRENCY") or 4)
        self._positive(concurrency)
        self.in_flight = asyncio.Semaphore(concurrency)
        # files and images are not text: the plugin cannot mask them. "allow" lets them through as they
        # are, "block" refuses the request.
        self.attachments = str(_setting(kwargs, "attachments", "OPAMI_ATTACHMENTS", "allow")).lower()
        if self.attachments not in ("allow", "block"):
            raise ValueError("Opami Protect: OPAMI_ATTACHMENTS must be allow or block")
        # "protect" masks; "monitor" detects and counts, and sends the original text on
        self.mode = str(_setting(kwargs, "mode_of_work", "OPAMI_MODE", "protect")).lower()
        if self.mode not in ("protect", "monitor"):
            raise ValueError("Opami Protect: OPAMI_MODE must be protect or monitor")
        self.monitor = self.mode == "monitor"
        # what monitor mode does when Opami Protect fails: monitoring must not take a gateway down, so it lets the request through
        self.monitor_on_error = str(_setting(kwargs, "monitor_on_error", "OPAMI_MONITOR_ON_ERROR", "allow")).lower()
        if self.monitor_on_error not in ("allow", "block"):
            raise ValueError("Opami Protect: OPAMI_MONITOR_ON_ERROR must be allow or block")
        self.pending_stats, self.rows_seen, self.flusher, self.stats_warned = {}, {}, None, None  # counters not yet written; time of the last warning
        self.models, self.models_at = None, None
        self.pending = OrderedDict()  # (LiteLLM call id, caller) -> what this call needs again when its answer comes
        self.anon = os.urandom(16).hex()  # keeps callers with no key apart from every other process's
        self.warned = False
        restore_for = _setting(kwargs, "mcp_restore", "OPAMI_MCP_RESTORE", "all")
        # which MCP tools your application calls through the gateway may receive real values in their arguments (tools
        # the proxy runs itself receive labels): all, none, or exact pairs `server/tool`,
        # a whole server `server/*`, or a tool of any server `*/tool`. No other form.
        self._reading = "OPAMI_MCP_RESTORE"
        self.mcp_restore = self._parse_restore(restore_for)
        self._reading = "the guardrail's mode or another of its LiteLLM fields"
        self._reading = "`mode`"
        _check_mode(kwargs.get("event_hook"))
        self.mcp_broken = bool(self._missing_for_mcp())
        if self.mcp_broken:
            log.error("Opami Protect: this LiteLLM lacks what MCP coverage needs (%s). Tool results may reach the model unmasked%s.",
                      ", ".join(self._missing_for_mcp()), "; in protect mode they are refused until that is resolved" if not self.monitor else "")
        if GuardrailEventHooks is not None:
            kwargs.setdefault("supported_event_hooks", [getattr(GuardrailEventHooks, n) for n in
                                                        ("pre_call", "post_call", "pre_mcp_call", "post_mcp_call")])
        super().__init__(**(kwargs if CustomGuardrail is not object else {}))
        # The plugin rewrites answers. On routes whose streams LiteLLM translates (the Anthropic Messages API,
        # /v1/messages) LiteLLM hands a stream to the guardrail's own hook below only when this is set;
        # otherwise it runs a path that checks the stream and drops every rewrite, labels included.
        self.mask_response_content = True

    # -- helpers

    @staticmethod
    def _parse_restore(value):
        """OPAMI_MCP_RESTORE as "all", "none" or (exact pairs, servers, tools). A bad entry is an error at start."""
        if isinstance(value, str) and value.strip().lower() in ("all", "none"):
            return value.strip().lower()
        entries = [x.strip() for x in (value.split(",") if isinstance(value, str) else value) if x.strip()]
        pairs, servers, tools = set(), set(), set()
        for entry in entries:
            server, slash, tool = entry.partition("/")
            if not slash or not server or not tool or (server == "*" and tool == "*"):
                raise ValueError(f"Opami Protect: OPAMI_MCP_RESTORE entry {entry!r} must be server/tool, server/* or */tool (or the whole value all or none)")
            if tool == "*":
                servers.add(server)
            elif server == "*":
                tools.add(tool)
            else:
                pairs.add((server, tool))
        return (frozenset(pairs), frozenset(servers), frozenset(tools))

    @staticmethod
    def _missing_for_mcp():
        """What the plugin relies on in LiteLLM for MCP calls and cannot find, by name. Empty when all is there."""
        mod = sys.modules.get("litellm.proxy.utils")
        if mod is None or CustomGuardrail is object:
            return []  # LiteLLM is not loaded (tests, the report command): nothing to check
        missing = []
        if not hasattr(getattr(mod, "ProxyLogging", None), "post_mcp_call_hook"):
            missing.append("ProxyLogging.post_mcp_call_hook")
        if not hasattr(CustomGuardrail, "should_run_guardrail"):
            missing.append("CustomGuardrail.should_run_guardrail")
        if GuardrailEventHooks is None or not all(hasattr(GuardrailEventHooks, n) for n in MCP_EVENTS):
            missing.append("GuardrailEventHooks.pre_mcp_call and post_mcp_call")
        try:
            import importlib
            importlib.import_module("litellm.proxy.mcp_server.guardrail_translation.handler")
        except Exception:
            missing.append("litellm.proxy.mcp_server.guardrail_translation")
        return missing

    def _refuse(self, reason, unavailable=False):
        msg = f"Opami Protect: {reason}; the request was not sent"
        exc = (RuntimeError(msg) if GuardrailRaisedException is None else
               GuardrailRaisedException(guardrail_name=getattr(self, "guardrail_name", "opami-protect"), message=msg))
        exc.opami_refusal = True  # the plugin's own decision, not a bug: it is counted, and monitor mode may let it through
        exc.opami_unavailable = unavailable  # Opami could not be reached in time: the one kind of failure OPAMI_ON_ERROR=allow may pass
        return exc

    def _key(self, *parts):
        # every part is length-prefixed, so no part can run into the next one, whatever it contains
        data = "\x1f".join(f"{len(p)}:{p}" for p in map(str, parts))
        return hmac.new(self.secret, data.encode(), hashlib.sha256).hexdigest()[:40]

    @staticmethod
    def _clean(value, cap=256):
        """An identifier from the caller or from LiteLLM, as a safe part of a key or a counter row: no control
        character (the row separator is one), and not longer than `cap` (a longer one is replaced by its hash)."""
        text = CONTROL_RX.sub("", str(value))
        return text if len(text) <= cap else "h:" + hashlib.sha256(text.encode()).hexdigest()[:32]

    def _scopes(self, request_data, logging_obj=None, mcp=False, client=False):
        """The dicts to read from. The caller (key, end user) is read only from what LiteLLM writes after it has
        authenticated the request: `metadata` and `litellm_metadata`, and for an MCP call the details of the
        call's own log object. `client=True` adds the places a client writes into, which is where a session id is
        found: it is only ever used together with the caller's key."""
        bases = [request_data]
        details = getattr(logging_obj, "model_call_details", None)  # the log object is LiteLLM's own
        if mcp and isinstance(details, dict):
            bases.append(details)
        out = [request_data] if client else []
        for base in bases:
            for name in ("metadata", "litellm_metadata") + (("litellm_params",) if mcp else ()):
                d = base.get(name)
                if isinstance(d, dict):
                    out.append(d)
                    if name == "litellm_params" and isinstance(d.get("metadata"), dict):
                        out.append(d["metadata"])
        return out

    def _identity(self, request_data, logging_obj=None, mcp=False):
        # Only the values count, not the names of the fields: the key of one caller is the same value on
        # chat, on the Responses API and on an MCP call, whatever field it sits in. A value a client writes
        # into a field LiteLLM does not overwrite only gives that client an identity of its own: the caller's
        # real key is always in the set too.
        scopes = self._scopes(request_data, logging_obj, mcp)
        pick = lambda names: sorted({self._clean(d[n]) for d in scopes for n in names if d.get(n)})
        owner, who = pick(OWNER_FIELDS), pick(END_USER_FIELDS)
        if not owner:
            if not self.warned:
                self.warned = True
                log.warning("Opami Protect: no LiteLLM key was found on a request. Its conversation is kept apart "
                            "from every other process's, and a conversation is found only by its exact history.")
            return _Ident("anon:" + self.anon, json.dumps(who), False, "no-key")
        return _Ident(json.dumps(owner), json.dumps(who), True, owner[0][:8])

    def _session(self, request_data, logging_obj=None, mcp=False):
        scopes = self._scopes(request_data, logging_obj, mcp, client=True)
        found = next((self._clean(d[n]) for n in SESSION_FIELDS for d in scopes if d.get(n)), "")
        return found or None

    def _tag(self, ident):
        # the mode is part of it: what monitor mode wrote is never read in protect mode, and the other way round
        return self._key("i", ident.owner, ident.who, self.mode)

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
        # no "y": the pointer was written before spellings were kept, none was known there
        for name, at in (("typed", "y"), ("seen", "z")):
            memory[name] = dict(list((memory.get(name) or {}).items())[:pointer.get(at, 0)])
        memory["tip"] = []
        return self._key("c", ident.owner, ident.who, os.urandom(8).hex()), memory

    async def _link(self, ident, key, conv, memory, same=()):
        """This call is the newest of its conversation: remember where it stands, for the next call. `key`,
        and the keys in `same`, all lead to this state; a call that starts from any other state is a fork."""
        memory["o"], memory["tip"] = self._tag(ident), [*same, key]
        await self.store.save(conv, memory)
        await self.store.save(key, {"ptr": conv, "e": len((memory.get("table") or {}).get("entries") or []),
                                    "m": len(memory["msgs"]), "y": len(memory.get("typed") or {}),
                                    "z": len(memory.get("seen") or {}), "o": self._tag(ident)})

    async def _link_response(self, ident, response_id, state):
        """The next request of a Responses API conversation names this answer in previous_response_id:
        let that id lead to this conversation's memory."""
        if not (ident.known and str(response_id).startswith("resp") and state):
            return
        async with self._locked(state["entry"]):
            memory = self._mine(await self.store.load(state["conv"]), ident)
            if memory:
                await self._link(ident, self._response_key(ident, response_id), state["conv"], memory, same=[state["entry"]])

    def _restore_values(self, memory, shown):
        """label -> what the caller gets back for it, only for the labels in `shown`: the spelling of a user message,
        else of another text the caller sent, else (unless hide_system_values) the first spelling seen."""
        values = {} if self.hide_system_values else values_of(memory["table"])
        values.update(memory.get("seen") or {})
        values.update(memory.get("typed") or {})
        return {k: v for k, v in values.items() if k in set(shown)}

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

    def _reach_failed(self):
        """The API could not be reached (a connection that cannot be opened, a 5xx): one count per request."""
        marks = _reach_marks.get()
        if marks is not None:
            if marks:
                return
            marks.append(1)
        self.breaker.fail()

    async def _api_down(self):
        """Whether the API itself is down, asked with a request that carries no content: GET /readyz, no key, a short
        timeout, the answer kept for a few seconds so it cannot be used to hammer the API. A 5xx or a connection error on a
        detection call counts as "unreachable" only when this fails too: otherwise it is about that call's own content, and
        one tenant could otherwise switch masking off for the others (OPAMI_ON_ERROR=allow) with content that makes the API fail."""
        now = time.monotonic()
        if self.health_at is not None and now - self.health_at < HEALTH_TTL:
            return not self.health
        try:
            r = await self.http.get(self.api_base + "/readyz", headers={"User-Agent": USER_AGENT},
                                    timeout=httpx.Timeout(HEALTH_TIMEOUT, connect=min(self.connect_timeout, HEALTH_TIMEOUT)))
            self.health = 200 <= r.status_code < 300
        except Exception:
            self.health = False
        self.health_at = time.monotonic()
        return not self.health

    async def _detect(self, text, table):
        """One call: the new text and the conversation's table in, the masked text and the updated table out.
        A refusal it raises is marked `unavailable` only when the API itself could not be reached (a connection that
        cannot be opened or a 5xx, and a health request that fails too), or when the breaker is open for that. A 5xx the
        health request does not confirm, a 429, a read timeout, waiting for a free slot of this gateway and every 4xx are
        refusals that OPAMI_ON_ERROR=allow never turns into "send it unmasked"."""
        body = {"model": self.model, "text": text, "output": "placeholders", "labels": table or {}}
        if self.exclude:
            body["exclude"] = self.exclude
        headers = {"Authorization": f"Bearer {self.api_key}", "User-Agent": USER_AGENT}
        until = _deadline.get() or time.monotonic() + self.deadline
        last = {"status": None, "unreachable": False}

        def left():
            if until - time.monotonic() <= 0:
                raise self._refuse("the API did not answer in the time allowed for one request", unavailable=last["unreachable"])
            return until - time.monotonic()

        def gate():
            if self.breaker.blocked():
                raise self._refuse("the API has not been answering and calls are paused for a short while", unavailable=True)

        gate()
        wait = left()
        try:
            await asyncio.wait_for(self.in_flight.acquire(), wait)
        except asyncio.TimeoutError:
            raise self._refuse("the API is busy")  # this gateway's own limit, not a failure of the API
        try:
            for attempt in range(8):
                if attempt and not self.breaker.owns_probe():  # a probe's own retries are not stopped by its own gate
                    gate()
                try:
                    r = await self.http.post(self.api_base + "/v1/detect", json=body, headers=headers,
                                             timeout=httpx.Timeout(min(60, left()), connect=min(self.connect_timeout, left())))
                except httpx.HTTPError as e:
                    unreachable = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)) and await self._api_down()
                    last["unreachable"] = unreachable
                    if unreachable:
                        self._reach_failed()
                    if attempt < 2:
                        await asyncio.sleep(min(0.5, left()))
                        continue
                    raise self._refuse(f"the API could not be reached ({type(e).__name__})", unavailable=unreachable)
                last["status"], last["unreachable"] = r.status_code, False
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict) or not isinstance(data.get("labels"), dict) or not isinstance(data.get("placeholder_text"), str):
                        raise self._refuse("the API did not return a label table")
                    self.breaker.ok()
                    self._count(text, data)
                    return data
                if r.status_code == 429:  # busy, not down: it moves nothing. A probe that gets one stays the probe
                    self.breaker.release()
                    await asyncio.sleep(min(self._wait(r, attempt), left()))
                    continue
                if r.status_code >= 500:
                    if not await self._api_down():  # the API is up: this answer is about this call's own content
                        raise self._refuse(f"the API answered {r.status_code}")
                    last["unreachable"] = True
                    self._reach_failed()
                    await asyncio.sleep(min(self._wait(r, attempt), left()))
                    continue
                self.breaker.release()  # a 4xx moves nothing, and gives a probe's slot up. 401, 402, 403, 413, 422 never fail open
                try:
                    code = (r.json().get("error") or {}).get("code") if "json" in r.headers.get("content-type", "") else ""
                except (ValueError, AttributeError):
                    code = ""
                raise self._refuse(f"the API answered {r.status_code} {code}".strip())
        finally:
            self.in_flight.release()
        raise self._refuse("the API is busy", unavailable=last["unreachable"])

    @staticmethod
    def _count(text, data):
        """Adds what the API found in `text` to the counters of the call: numbers per type, never a value."""
        tally = _tally.get()
        if tally is None:
            return
        entries = data["labels"].get("entries") or []
        types = {e.get("placeholder"): e.get("type") or "unknown" for e in entries}
        sizes = {e.get("placeholder"): len(e.get("text") or "") for e in entries}
        for label, n in (Counter(LABEL_RX.findall(data["placeholder_text"])) - Counter(LABEL_RX.findall(text))).items():
            kind = types.get(label, "unknown")
            tally["types"][kind] = tally["types"].get(kind, 0) + n
            tally["detections"] += n
            tally["private_chars"] += n * sizes.get(label, 0)
        tally["chars"] += int((data.get("usage") or {}).get("characters") or len(text))

    async def _mask(self, texts, memory, shown, keep=True):
        """Masked versions of `texts`: from the memory when known, from the API when new.
        `shown` collects the labels this call shows to the model: the ones the API issued for a value in the text,
        not label-like text somebody typed. With keep=False (monitor mode) the memory holds only the fingerprint of each
        text, so a known text is not sent again, and no table and no masked text is kept."""
        out = []
        for t in texts:
            if not isinstance(t, str) or not t.strip():
                out.append(t)
                continue
            fp = self._fp(t)
            # not seen; in protect mode also: seen only by monitor mode, which keeps no masked text (None)
            if (fp not in memory["msgs"]) if not keep else (memory["msgs"].get(fp) is None):
                pieces = []
                for piece in split_text(t):
                    if piece.strip():
                        data = await self._detect(piece, memory["table"] if keep else {})
                        if keep:
                            memory["table"] = data["labels"]
                        piece = data["placeholder_text"]
                    pieces.append(piece)
                memory["msgs"][fp] = "".join(pieces) if keep else None  # None: seen, with no masked text to give back
            masked = memory["msgs"][fp] if keep else t
            shown.update(set(LABEL_RX.findall(masked)) - set(LABEL_RX.findall(t)))
            shown.update((memory.get("own") or {}).get(fp, ()))  # a tool result this plugin masked: the labels it issued for it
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

    def should_run_guardrail(self, data, event_type):
        """LiteLLM asks this before it runs a guardrail, naming the event. For an MCP event the plugin notes
        which request object it was asked about: that is how it knows, later, that apply_guardrail is called for
        a tool call. Nothing in the client's request body takes part in that."""
        ok = getattr(super(), "should_run_guardrail", lambda **_: True)(data=data, event_type=event_type)
        event = str(getattr(event_type, "value", event_type))
        if event in MCP_EVENTS and isinstance(data, dict):
            now = time.monotonic()
            self._sweep_seen(now)
            while len(self.mcp_seen) >= MAX_CALLS:
                self.mcp_seen.popitem(last=False)
            self.mcp_seen[id(data)] = (data, event, now)  # holds the object, so its id cannot be reused meanwhile
        return ok

    def _sweep_seen(self, now):
        """Drops the request objects noted for an MCP event that is more than SEEN_TTL old: they hold arguments and headers."""
        while self.mcp_seen and now - next(iter(self.mcp_seen.values()))[2] > SEEN_TTL:
            self.mcp_seen.popitem(last=False)

    def _is_mcp(self, request_data, logging_obj):
        """Whether LiteLLM is asking about an MCP tool call (its arguments, or its result). Decided from what
        the proxy did: the MCP event it asked should_run_guardrail about for this very request object, or the
        call type of the log object LiteLLM made for the call. Never from keys of the request body, which a client writes."""
        self._sweep_seen(time.monotonic())
        seen = self.mcp_seen.get(id(request_data))
        if seen and seen[0] is request_data:
            return True
        kind = None if isinstance(logging_obj, dict) else getattr(logging_obj, "call_type", None)
        return str(getattr(kind, "value", kind)) == "call_mcp_tool"

    async def apply_guardrail(self, inputs, request_data, input_type, logging_obj=None):
        self._check_set_up()
        mcp = self._is_mcp(request_data, logging_obj)
        counted = (input_type == "request") != mcp  # a request, or the result of an MCP tool
        tally, error = new_tally(), None
        # a copy to go back to: a failed call may have masked some of the strings before it failed
        before = copy.deepcopy(inputs) if self.on_error == "allow" and not self.monitor else None
        token, marks, probe = _tally.set(tally), _reach_marks.set([]), _probe_owner.set(None)
        try:
            out = await self._apply(inputs, request_data, input_type, logging_obj, mcp)
        except Exception as e:
            if self.monitor and self.monitor_on_error == "allow":
                log.warning("Opami Protect: the request was let through after an error (%s): monitor mode does not stop traffic", type(e).__name__)
                tally["errors"] += 1
                out = inputs
            elif before is not None and getattr(e, "opami_unavailable", False) and self._allow_open():
                # OPAMI_ON_ERROR=allow, and Opami could not be reached: the original goes on, unmasked. No state
                # was kept for this call, so nothing is restored in its answer, and nothing it sent counts as masked.
                log.warning("Opami Protect: the request %s was sent unmasked, Opami could not be reached (%s)",
                            self._call_id(request_data, logging_obj), type(e).__name__)
                inputs.clear()
                inputs.update(before)
                tally["failed_open"] += 1
                out = inputs
            elif getattr(e, "opami_refusal", False):
                tally["refused"] += 1
                error = e
            else:
                raise
        finally:
            _tally.reset(token)
            _reach_marks.reset(marks)
            _probe_owner.reset(probe)
        await self._record(request_data, logging_obj, mcp, counted, tally)
        if error:
            raise error
        return out

    def _allow_open(self):
        """Whether OPAMI_ON_ERROR=allow may still let a request through. Not when the breaker has been open for more than
        OPAMI_ALLOW_MAX_SECONDS in a row: a long outage is not left to run unmasked unnoticed, requests are
        refused until one call to the API succeeds."""
        if self.breaker.open_for() <= self.allow_max:
            return True
        if not self.breaker.reported:
            self.breaker.reported = True
            log.error("Opami Protect: the API has been unreachable for more than %d seconds. OPAMI_ON_ERROR=allow no longer "
                      "applies: requests are refused until a call to the API succeeds.", self.allow_max)
        return False

    @staticmethod
    def _call_id(request_data, logging_obj):
        return str(request_data.get("litellm_call_id") or getattr(logging_obj, "litellm_call_id", None) or "unknown")

    def _known_models(self):
        """The model names LiteLLM is configured with, or None when they cannot be read."""
        now = time.monotonic()
        if self.models_at is None or now - self.models_at > 60:
            self.models_at, self.models = now, None
            try:
                router = getattr(sys.modules.get("litellm.proxy.proxy_server"), "llm_router", None)
                names = set(router.get_model_names()) if router is not None else set()
                self.models = names or None
            except Exception:
                self.models = None
        return self.models

    def _model_label(self, request_data, logging_obj, mcp):
        """The model of a call as a row label: LiteLLM's own name for it when there is one, only characters a model name
        has, at most 64 of them, and `other` when it is not a configured model: a client chooses the string it sends."""
        if mcp:
            return "mcp"
        own = None if isinstance(logging_obj, dict) else getattr(logging_obj, "model", None)
        name = re.sub(r"[^A-Za-z0-9._:/@+-]", "", str(own or request_data.get("model") or ""))[:64]
        known = self._known_models()
        return "unknown" if not name else (name if known is None or name in known else "other")

    async def _record(self, request_data, logging_obj, mcp, counted, tally):
        """Adds this call to today's counters: per key, model and direction. Counts only, and kept in memory here:
        a background task writes them to the store every few seconds, so no request waits for the store."""
        if not (counted or tally["refused"] or tally["errors"] or tally["failed_open"]):
            return
        try:
            tally["requests"], tally["flagged"] = int(counted), int(counted and tally["detections"] > 0)
            scopes = self._scopes(request_data, logging_obj, mcp)
            ident = self._identity(request_data, logging_obj, mcp)
            who = next((self._clean(d[n], 64) for n in ALIAS_FIELDS for d in scopes if d.get(n)), None) or ident.label
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            row = ROW_SEP.join((who, self._model_label(request_data, logging_obj, mcp), "tool_result" if mcp else "request"))
            seen = self.rows_seen.setdefault(day, set())
            if row not in seen and len(seen) >= STATS_ROWS:  # a bound on the rows of a day: the rest go into one row
                row = ROW_SEP.join(("other", "other", "tool_result" if mcp else "request"))
            seen.add(row)
            for old in [d for d in self.rows_seen if d != day]:
                del self.rows_seen[old]
            merge_rows(self.pending_stats.setdefault(day, {}), {row: tally})
            self._ensure_flusher()
        except Exception as e:
            log.warning("Opami Protect: the counters could not be recorded (%s)", type(e).__name__)

    def _ensure_flusher(self):
        loop = asyncio.get_running_loop()
        if self.flusher is None or self.flusher.done() or self.flusher.get_loop() is not loop:
            self.flusher = loop.create_task(OpamiProtect._flush_loop(weakref.ref(self)))

    @staticmethod
    async def _flush_loop(ref):
        """Writes the counters every few seconds. It holds the guardrail only weakly: when a reload replaces the guardrail, the old
        one goes away and this task ends with it."""
        try:
            while ref() is not None:
                await asyncio.sleep(STATS_FLUSH)
                if ref() is None:
                    return
                await ref().flush_stats()
        except asyncio.CancelledError:  # the gateway is shutting down: one last write
            if ref() is not None:
                await ref().flush_stats()

    async def close(self):
        """Stops the background writer and writes what it still holds."""
        if self.flusher is not None and not self.flusher.done():
            self.flusher.cancel()
            try:
                await self.flusher
            except asyncio.CancelledError:
                pass
        await self.flush_stats()

    async def flush_stats(self):
        """Writes the counters held in memory to the store. A write that fails or takes too long is dropped, with one warning a minute at most."""
        pending, self.pending_stats = self.pending_stats, {}
        for day, inc in pending.items():
            try:
                await asyncio.wait_for(self.store.stats_add(day, inc), STATS_TIMEOUT)
            except Exception as e:
                if self.stats_warned is None or time.monotonic() - self.stats_warned > 60:
                    self.stats_warned = time.monotonic()
                    log.warning("Opami Protect: the counters could not be written to the store and were dropped (%s)", type(e).__name__)

    def _checks_mcp_results(self, request_data):
        """Whether LiteLLM will ask this guardrail about the results of this request's MCP tools. Asks the parent: our own
        should_run_guardrail would note the request as an MCP call."""
        if self.mcp_broken:
            return False
        parent = getattr(super(), "should_run_guardrail", None)
        if parent is None:
            return "post_mcp_call" in _modes(getattr(self, "event_hook", None))
        event = getattr(GuardrailEventHooks, "post_mcp_call", None)
        return event is not None and bool(parent(data=request_data, event_type=event))

    async def _refuse_unchecked_tools(self, request_data):
        if not self.monitor:
            why = await _unchecked_tools(request_data, self._checks_mcp_results(request_data))
            if why:
                raise self._refuse(why)

    def _put_back(self, request_data):
        """Undoes what the scan-time pass replaced in this request, so that one pass with one label table masks all of it,
        and forgets the originals. Returns what each replaced text goes back to."""
        done = self.first_pass.pop(id(request_data), None)
        if not done:
            return {}
        _, before, timer = done
        timer.cancel()
        was = {holder[key]: value for holder, key, value in before}
        for holder, key, value in before:
            holder[key] = value
        return was

    async def _apply(self, inputs, request_data, input_type, logging_obj, mcp):
        if input_type == "request":
            was = self._put_back(request_data)
        else:  # the answer: only forget, the request keeps its labels (LiteLLM's log callbacks share its objects)
            was, done = {}, self.first_pass.pop(id(request_data), None)
            if done:
                done[2].cancel()
        if was and inputs.get("texts"):  # LiteLLM may have read some of them after the scan
            inputs["texts"] = [was.get(t, t) if isinstance(t, str) else t for t in inputs["texts"]]
        if mcp:
            return await self._apply_mcp(inputs, request_data, input_type, logging_obj)
        # first of all, also for a request with no text at all
        if input_type == "request" and not self.monitor and self.attachments == "block" and (inputs.get("images") or _has_attachment(request_data)):
            raise self._refuse("the request carries a file or an image, and this gateway is set to refuse them")
        if input_type == "request":
            await self._refuse_unchecked_tools(request_data)
        texts = inputs.get("texts") or []
        ident = self._identity(request_data)
        if input_type != "request" and not self.monitor:
            await self._link_response(ident, getattr(request_data.get("response"), "id", None), self._get_call(request_data, ident))
        unread = _unread(request_data) if input_type == "request" else []
        if not texts and not inputs.get("tool_calls") and not unread:
            return inputs

        if input_type == "request":
            # a caller whose key is unknown is found by its exact history only: a session id or a response
            # id it names could be somebody else's
            named = self._session(request_data) if ident.known else None
            prev = request_data.get("previous_response_id")
            prev = prev if isinstance(prev, str) and prev and ident.known and not named else None
            # without any text of a message, the tool calls and documents tell one conversation from another
            hist = [t if isinstance(t, str) else repr(t) for t in texts] or [holder[key] for holder, key, _ in unread]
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
                        return (await self._mask([s], memory, shown, keep=not self.monitor))[0] if len(s) > 2 or not s.isascii() else s

                    masked = await self._mask(texts, memory, shown, keep=not self.monitor) if texts else texts
                    # what LiteLLM hands to no guardrail; not part of `hist`, so a history is still found
                    plain = [h[k] for h, k, arguments in unread if not arguments]
                    plain = iter(await self._mask(plain, memory, shown, keep=not self.monitor) if plain else [])
                    rewritten = []
                    for holder, key, arguments in unread:
                        if arguments:
                            call = {"function": {"arguments": holder[key]}}
                            await self._tool_calls({"tool_calls": [call]}, mask_one)
                            rewritten.append((holder, key, call["function"]["arguments"]))
                        else:
                            rewritten.append((holder, key, next(plain)))
                    # monitor mode counts what the API finds, and sends the original on
                    await self._tool_calls({"tool_calls": copy.deepcopy(inputs.get("tool_calls"))} if self.monitor else inputs, mask_one)
                    if not self.monitor:  # written only when all of it was masked
                        for holder, key, value in rewritten:
                            holder[key] = value
                        if texts:
                            inputs["texts"] = masked
                finally:
                    _deadline.reset(token)
                if not self.monitor:  # the labels this conversation has shown to the model: all an MCP call may restore
                    memory["shown"] = sorted(set(memory.get("shown") or []) | shown)
                    for name, said in zip(("typed", "seen"), caller_texts(request_data)):
                        note_spellings(memory["table"], said, memory.setdefault(name, {}))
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
        if not state and not stream and not self.monitor and ("mcp_tool_call_metadata" in request_data or request_data.get("call_type") == "call_mcp_tool"):
            # the details of an MCP call, and no way to tell which call: never pass such a result on untouched
            raise self._refuse("this looks like the result of an MCP tool, and the plugin could not tell which call it belongs to")
        if not memory:
            return inputs
        if self.monitor:  # nothing is restored; the answer comes back as history: its fingerprint, not its text, is kept
            await self._remember(state, ident, [(t, None) for t in texts])  # the fingerprint only
            return inputs
        # only labels this very call showed to the model are put back: a label from elsewhere, or
        # one the user typed, stays as it is
        values = self._restore_values(memory, state["shown"])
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

    # -- MCP tool calls: LiteLLM asks the guardrail about the arguments of a call (pre_mcp_call, input_type
    # "request") and about its result (post_mcp_call, input_type "response"). Here it is the other way round
    # from a model call: the arguments carry labels the model wrote and go to a tool that needs the real
    # values, and the result carries real values and goes to the model.

    def _may_restore(self, request_data, logging_obj):
        """Whether the tool being called may receive real values (OPAMI_MCP_RESTORE). The tool and the server are read only
        from LiteLLM's own record of the call it is about to run (the log object's `mcp_tool_call_metadata`), never
        from the request body, which a caller writes. No record, no restore."""
        if self.mcp_restore in ("all", "none"):
            return self.mcp_restore == "all"
        details = None if isinstance(logging_obj, dict) else getattr(logging_obj, "model_call_details", None)
        meta = details.get("mcp_tool_call_metadata") if isinstance(details, dict) else None
        tool, server = (meta or {}).get("name"), (meta or {}).get("mcp_server_name")
        if not (isinstance(tool, str) and isinstance(server, str) and tool and server):
            return False
        pairs, servers, tools = self.mcp_restore
        return (server, tool) in pairs or server in servers or tool in tools

    @staticmethod
    def _relabel(text, token):
        """The labels of a result that belongs to no conversation, in a namespace of their own: [PERSON_1] becomes
        [PERSON_c9f2_1]. Such a label is never one of a conversation's, so it is never restored to somebody's value."""
        return LABEL_RX.sub(lambda m: re.sub(r"_(\d+)\]$", f"_{token}_\\1]", m.group(0)), text)

    async def _apply_mcp(self, inputs, request_data, input_type, logging_obj):
        texts = inputs.get("texts") or []
        if not texts:
            return inputs
        ident = self._identity(request_data, logging_obj, mcp=True)
        # The conversation is the session the caller names on the call, under the caller's key and end user, read
        # from the same fields as on chat. A call that finds no such conversation belongs to none. A caller whose
        # key is unknown is never tied to one.
        named = self._session(request_data, logging_obj, mcp=True) if ident.known and not self.monitor else None
        entry = self._key("s", ident.owner, ident.who, named) if named else None
        if input_type == "request":
            memory = self._mine(await self.store.load(entry), ident) if entry and self._may_restore(request_data, logging_obj) else None
            if memory:  # only labels the model was shown in this conversation, and only for a tool the operator allows
                shown = memory.get("shown") or []
                # a tool needs the real value; with hide_system_values it gets what an answer would
                values = (self._restore_values(memory, shown) if self.hide_system_values
                          else {k: v for k, v in values_of(memory["table"]).items() if k in set(shown)})
                inputs["texts"] = [restore(t, values) if isinstance(t, str) else t for t in texts]
            return inputs
        if self.mcp_broken and not self.monitor:
            raise self._refuse("this LiteLLM lacks something the plugin needs to cover MCP calls, so tool results are refused until that is resolved")
        masked = await self._mask_result(texts, request_data, logging_obj)
        if not self.monitor:
            inputs["texts"] = masked
        return inputs

    async def _mask_result(self, texts, request_data, logging_obj):
        """The texts of an MCP tool result, masked: with the table of the conversation the call names (under the same key and
        end user), else with a table that lives for this call only, in a label namespace of its own."""
        ident = self._identity(request_data, logging_obj, mcp=True)
        named = self._session(request_data, logging_obj, mcp=True) if ident.known and not self.monitor else None
        entry = self._key("s", ident.owner, ident.who, named) if named else None

        async def mask_all(memory, keep):
            issued_all, out = set(), []
            for t in texts:
                if not (isinstance(t, str) and (len(t) > 2 or not t.isascii())):
                    out.append(t)
                    continue
                issued = set()
                masked = (await self._mask([t], memory, issued, keep=keep))[0]
                out.append(masked)
                if keep and masked != t:  # it comes back as history: known, and the labels issued for it are shown
                    own = memory.setdefault("own", {})
                    memory["msgs"][self._fp(masked)] = masked
                    own[self._fp(masked)] = sorted(set(LABEL_RX.findall(masked)) - set(LABEL_RX.findall(t)))
                    issued_all |= issued
                    while len(own) > 500:
                        own.pop(next(iter(own)))
            if keep:
                memory["shown"] = sorted(set(memory.get("shown") or []) | issued_all)
            return out

        token, masked = _deadline.set(time.monotonic() + self.deadline), None
        try:
            if entry:
                async with self._locked(entry):
                    memory = self._mine(await self.store.load(entry), ident)
                    if memory:
                        masked = await mask_all(memory, True)
                        memory["o"] = self._tag(ident)
                        await self.store.save(entry, memory)
            if masked is None:  # a table that lives for this call only, with labels no conversation can mistake for its own
                tag = "c" + os.urandom(2).hex()
                masked = [self._relabel(m, tag) if isinstance(m, str) else m for m in await mask_all({"table": {}, "msgs": {}}, not self.monitor)]
        finally:
            _deadline.reset(token)
        return masked

    # -- the checks LiteLLM makes for every request, also one with no text

    async def async_scan_request_attachments(self, data, call_type=None, **kwargs):
        """LiteLLM calls this before the model for every request, while apply_guardrail is not called for
        a request without text (an image alone)."""
        self._check_set_up()
        try:
            await self._refuse_unchecked_tools(data)
            if self.attachments == "block" and not self.monitor and _has_attachment(data):
                raise self._refuse("the request carries a file or an image, and this gateway is set to refuse them")
        except Exception:
            tally = new_tally()
            tally["refused"] = 1
            await self._record(data, None, False, True, tally)
            raise
        # LiteLLM does not call apply_guardrail for a request whose only text is a document or an earlier tool call
        self._put_back(data)
        if not _has_message_text(data) and _unread(data):
            before = [(holder, key, holder[key]) for holder, key, _ in _unread(data)]
            await self.apply_guardrail({"texts": []}, data, "request")
            if not self.monitor:
                # kept in memory only, until LiteLLM's own call for this request, its answer, or SEEN_TTL seconds
                timer = asyncio.get_running_loop().call_later(SEEN_TTL, self.first_pass.pop, id(data), None)
                self.first_pass[id(data)] = (data, before, timer)
                while len(self.first_pass) > MAX_CALLS:
                    self.first_pass.popitem(last=False)[1][2].cancel()

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """LiteLLM calls this with the settings of the chosen model merged into the request: a vector store or a
        tool set there is in no request a guardrail sees."""
        if self.should_run_guardrail(data=kwargs, event_type=getattr(GuardrailEventHooks, "pre_call", "pre_call")):
            self._check_set_up()
            await self._refuse_unchecked_tools(kwargs)
        parent = getattr(super(), "async_pre_call_deployment_hook", None)
        return await parent(kwargs, call_type) if parent else kwargs

    async def async_post_mcp_tool_call_hook(self, kwargs, response_obj, start_time, end_time):
        """LiteLLM hands this the content blocks of an MCP tool result, for every guardrail whether or not it was chosen for the
        call, and apply_guardrail gets only the plain text blocks. So this is where the other blocks are dealt with:
        - the text of an embedded resource is masked like any other result text (an error here is not seen by LiteLLM, so a
          failure replaces the block: it never goes on unmasked);
        - an image, an audio block, a file or a binary resource is replaced by a short text with OPAMI_ATTACHMENTS=block,
          and goes on as it is with allow.
        Monitor mode leaves the result as it is."""
        blocks = getattr(response_obj, "mcp_tool_call_response", None)
        if self.broken:  # before anything that reads a setting: the setup stopped somewhere on the way
            return self._remove_blocks(kwargs, response_obj)
        if self.monitor or not isinstance(blocks, list) or not isinstance(kwargs, dict):
            return None
        kind = lambda b: str(_get(b, "type"))
        resource_text = lambda b: _get(_get(b, "resource"), "text") if kind(b) == "resource" else None
        wants = [b for b in blocks if kind(b) != "text"]
        if not wants:
            return None
        event = getattr(GuardrailEventHooks, "post_mcp_call", "post_mcp_call")
        if self.should_run_guardrail(data=kwargs, event_type=event) is not True:
            return None  # this guardrail was not chosen for the call
        notice_text = "[A file or an image in this tool result was removed: Opami Protect is set to refuse them.]"
        notice = _text_block
        tally, out, changed = new_tally(), [], False
        for b in blocks:
            text = resource_text(b)
            if kind(b) == "text":
                out.append(b)
            elif isinstance(text, str):  # an embedded text resource: it is text
                try:
                    masked = (await self._mask_result([text], kwargs, None))[0]
                    _set(_get(b, "resource"), "text", masked)
                    out.append(b)
                except Exception as e:
                    tally["refused"] += 1
                    out.append(notice("[A text resource in this tool result was removed: Opami Protect could not check it.]"))
                    log.warning("Opami Protect: an embedded text resource of a tool result was removed (%s)", type(e).__name__)
                changed = True
            elif self.attachments == "block":
                tally["refused"] += 1
                out.append(notice(notice_text))
                changed = True
            else:
                out.append(b)
        if not changed:
            return None
        response_obj.mcp_tool_call_response = out
        if tally["refused"]:
            await self._record(kwargs, None, True, False, tally)
        return response_obj

    def _remove_blocks(self, kwargs, response_obj):
        """A guardrail that is not set up checks nothing: every block of an MCP result that is not plain text is
        replaced. The plain text is refused by apply_guardrail."""
        blocks = getattr(response_obj, "mcp_tool_call_response", None)
        if not isinstance(blocks, list) or all(str(_get(b, "type")) == "text" for b in blocks):
            return None
        try:
            event = getattr(GuardrailEventHooks, "post_mcp_call", "post_mcp_call")
            if self.should_run_guardrail(data=kwargs, event_type=event) is not True:
                return None  # this guardrail was not chosen for the call
        except Exception:  # it cannot be told: remove
            pass
        notice = _text_block("[A part of this tool result was removed: Opami Protect is not set up correctly and could not check it.]")
        response_obj.mcp_tool_call_response = [b if str(_get(b, "type")) == "text" else notice for b in blocks]
        return response_obj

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
        self._check_set_up()
        ident = self._identity(request_data)
        state = self._get_call(request_data, ident)
        if self.monitor:  # nothing is restored, the answer is only noted as known history
            said = {}
            try:
                async for item in response:
                    for choice in getattr(item, "choices", None) or []:
                        part = getattr(getattr(choice, "delta", None), "content", None)
                        if isinstance(part, str):
                            said[("t", getattr(choice, "index", 0))] = said.get(("t", getattr(choice, "index", 0)), "") + part
                    kind = str(getattr(_get(item, "type"), "value", _get(item, "type")))
                    if kind == "response.output_text.delta" and isinstance(_get(item, "delta"), str):
                        k = (_get(item, "item_id"), _get(item, "content_index"))
                        said[k] = said.get(k, "") + _get(item, "delta")
                    yield item
            finally:
                self._get_call(request_data, ident, pop=True)
            memory = self._mine(await self.store.load(state["conv"]), ident) if state else None
            if memory:
                await self._remember(state, ident, [(t, None) for t in said.values()])
            return
        memory = self._mine(await self.store.load(state["conv"]), ident) if state else None
        values = self._restore_values(memory, state["shown"]) if memory else {}
        streams, sse, linked, finished = {}, _SSE(values), False, False
        try:
            try:
                async for item in response:
                    if isinstance(item, (bytes, str)):  # an Anthropic Messages stream, as server-sent event bytes
                        items = sse.feed(item)
                    else:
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
                for out in self._release(streams) + sse.end():
                    yield out
                raise
            for out in self._release(streams) + sse.end():  # a stream that ended without a finish: nothing is lost
                yield out
            finished = True
        finally:
            self._get_call(request_data, ident, pop=True)
        if finished and memory:
            await self._remember(state, ident, [(s.out, s.raw) for k, s in streams.items() if k[0] in ("t", "output_text")] + sse.said())
            try:  # the guardrail's own log entry for this call, which LiteLLM writes for the calls it handles itself
                self.add_standard_logging_guardrail_information_to_request_data(
                    guardrail_json_response={"streamed": True}, request_data=request_data, guardrail_status="success",
                    event_type=GuardrailEventHooks.post_call, guardrail_provider="opami-protect")
            except Exception:
                pass



# ---------------- the report ----------------

def summarize(rows_by_day, days):
    """The counters of the given days, in total and by key, by model and by direction."""
    out = {"total": new_tally(), "by_key": {}, "by_model": {}, "by_direction": {}}
    for day in days:
        for row, tally in (rows_by_day.get(day) or {}).items():
            who, model, direction = (row.split(ROW_SEP) + ["", "", ""])[:3]
            merge_rows({"all": out["total"]}, {"all": tally})
            for table, name in (("by_key", who), ("by_model", model), ("by_direction", direction)):
                merge_rows(out[table], {name: tally})
    return out


def build_report(rows_by_day, days, today):
    """The counters of the last `days` days, and of the `days` days before them, as plain numbers."""
    day = lambda back: (today - timedelta(days=back)).isoformat()
    now, before = [day(i) for i in range(days - 1, -1, -1)], [day(i) for i in range(2 * days - 1, days - 1, -1)]
    return {"period": {"from": now[0], "to": now[-1], "days": days},
            "current": summarize(rows_by_day, now), "previous": summarize(rows_by_day, before)}


def _share(t):
    return 100.0 * t["flagged"] / t["requests"] if t["requests"] else 0.0


def _change(now, before):
    return "no earlier data" if not before else f"{100.0 * (now - before) / before:+.0f}% on the period before ({before:,})"


def render_text(rep):
    """The report as plain text a manager can read. Counts only: no value and no text of any request."""
    cur, prev, per = rep["current"]["total"], rep["previous"]["total"], rep["period"]
    lines = [f"Opami Protect report: {per['from']} to {per['to']} ({per['days']} day{'s' if per['days'] != 1 else ''})", ""]
    lines.append(f"Requests checked:                 {cur['requests']:,}")
    if prev["requests"]:
        lines.append(f"Requests with private data:       {cur['flagged']:,} ({_share(cur):.1f}%), "
                     f"{_share(cur) - _share(prev):+.1f} points against the period before ({_share(prev):.1f}%)")
    else:
        lines.append(f"Requests with private data:       {cur['flagged']:,} ({_share(cur):.1f}%), no earlier data")
    lines.append(f"Private details found:            {cur['detections']:,}, {_change(cur['detections'], prev['detections'])}")
    lines.append(f"Sent for detection:               {cur['chars']:,} characters")
    lines.append(f"Requests refused:                 {cur['refused']:,}")
    lines.append(f"Errors let through (monitor):     {cur['errors']:,}")
    lines.append(f"Sent on unmasked, Opami down:     {cur['failed_open']:,}")
    lines += ["", "Most common types of private data"]
    kinds = sorted(cur["types"].items(), key=lambda kv: -kv[1])[:10]
    lines += [f"  {n:>8,}  {kind}" for kind, n in kinds] or ["  none found"]
    for title, table in (("By key", "by_key"), ("By model", "by_model"), ("By direction", "by_direction")):
        lines += ["", title, f"  {'':<28}{'requests':>10}{'with data':>11}{'share':>8}{'details':>10}"]
        for name, t in sorted(rep["current"][table].items(), key=lambda kv: -kv[1]["detections"])[:10]:
            lines.append(f"  {name[:27]:<28}{t['requests']:>10,}{t['flagged']:>11,}{_share(t):>7.1f}%{t['detections']:>10,}")
    lines += ["", "What masking would have changed",
              f"  Masking would send no more text than this report: the {cur['chars']:,} characters were already sent to Opami Protect for detection."
              f" It would have kept {cur['private_chars']:,} characters of private data ({cur['detections']:,} details) away from the models."]
    return "\n".join(lines) + "\n"


def render_report(rep, fmt):
    if fmt == "json":
        return json.dumps(rep, indent=1, sort_keys=True) + "\n"
    text = render_text(rep)
    if fmt == "html":
        import html
        return ("<!doctype html><meta charset=\"utf-8\"><title>Opami Protect report</title>"
                f"<pre style=\"font: 14px/1.5 ui-monospace, monospace\">{html.escape(text)}</pre>\n")
    return text


def main(argv=None):
    """`python -m opami_guardrail report --days 7`: the counters from the gateway's Redis."""
    ap = argparse.ArgumentParser(prog="python -m opami_guardrail", description="Opami Protect for LiteLLM")
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("report", help="what private data the gateway sent on, from the counters")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--format", choices=("md", "html", "json"), default="md")
    r.add_argument("--out", help="write the report to this file instead of the screen")
    args = ap.parse_args(argv)
    url, key = os.environ.get("OPAMI_REDIS_URL"), os.environ.get("OPAMI_API_KEY")
    if not (url and key):
        print("The counters are kept in the gateway's Redis. Set OPAMI_REDIS_URL and OPAMI_API_KEY to the values the gateway uses.\n"
              "Without Redis the counters exist only inside the running gateway process, and no report can be made from them.", file=sys.stderr)
        return 2
    if not 1 <= args.days <= STATS_DAYS // 2:
        print(f"--days must be between 1 and {STATS_DAYS // 2}: the counters are kept {STATS_DAYS} days and the report compares two periods.", file=sys.stderr)
        return 2
    today = datetime.now(timezone.utc).date()
    store = RedisStore(url, 3600, key.encode())
    rows = asyncio.run(store.stats_read([(today - timedelta(days=i)).isoformat() for i in range(2 * args.days)]))
    out = render_report(build_report(rows, args.days, today), args.format)
    if args.out:
        with open(args.out, "w") as f:
            f.write(out)
    else:
        sys.stdout.write(out)
    return 0


def report_main():
    """The command `opami-protect-report`."""
    sys.exit(main(["report"] + sys.argv[1:]))


if __name__ == "__main__":
    sys.exit(main())
