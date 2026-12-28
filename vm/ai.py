"""Perihel AI processor — NVIDIA NIM (free API) with tool calls + memory.

Runs ON the VM but no inference happens here: this module only orchestrates
HTTP calls to integrate.api.nvidia.com. Rate-limited (min gap between calls)
and retry-once semantics live here too.

Tool protocol: up to two model turns with parallel tool calls. Write tools
(capture_update / reminder_create / memory_write) finish the turn; read tools
(search_web / fetch_url / reminder_list / reminder_cancel / memory_search)
run immediately and their results go back to the model for a second turn,
so it can answer questions using what it found. If the model returns plain
text instead of tool calls (unsupported/changed API), we fall back to a
strict-JSON prompt so processing still succeeds.
"""
import base64
import fcntl
import http.client
import io
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DATA_DIR = os.environ.get("PERIHEL_SYNC_DIR", "/opt/perihel-sync")
NIM_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
MODEL = os.environ.get("PERIHEL_AI_MODEL", "meta/llama-3.2-11b-vision-instruct")

# Vision model chain (issue #1). The old default vision model,
# meta/llama-3.2-11b-vision-instruct, reached end of life on 2026-11-05 and
# now answers 410, while the text fallbacks cannot see the image at all.
# Vision therefore keeps its own chain: the 90B Llama vision model answers
# the strict-JSON prompt directly (~10 s, 30 output tokens); Nemotron VL is
# the backup but is a reasoning model, so it only helps when it finishes
# inside max_tokens. Override with PERIHEL_VISION_MODEL /
# PERIHEL_VISION_FALLBACKS.
VISION_MODEL = os.environ.get("PERIHEL_VISION_MODEL",
                              "meta/llama-3.2-90b-vision-instruct")
VISION_FALLBACKS = [m.strip() for m in os.environ.get(
    "PERIHEL_VISION_FALLBACKS",
    "nvidia/nemotron-3.5-super-vl-120b-a12b").split(",") if m.strip()]

# Roles — each may have its own NVIDIA key (see get_nim_key). The role
# picks the KEY and the rate limiter; it does NOT pick the model (the
# model is threaded separately, per call).
ROLES = ("bot", "worker", "default")
DEFAULT_ROLE = "default"

MIN_CALL_GAP_S = 1.6        # global minimum gap between NIM call starts.
# The free tier allows 40 req/min per key (one call per 1.5 s) and all
# roles share the one nim.key, so the limiter is global per key, not
# per role: a file lock plus a last-call timestamp in DATA_DIR spaces
# call starts across bot, worker, digest and server processes.
# 1.6 s = 37.5/min, under the limit with margin. If the files cannot
# be written, an in-process limiter is the fallback, never a crash.
RETRY_AFTER_S = 120         # retry-once window
_last_call_global = 0.0     # in-process fallback limiter state
_rate_lock = threading.Lock()
_call_counts: dict[str, int] = {}   # role -> NIM calls made this process

# No shared connection: every call opens a fresh HTTPSConnection with
# the caller's own timeout. The old shared connection kept the first
# call's socket timeout for every later call and serialised all roles
# behind one lock (measured 2026-12-28: a timeout=1 call took 7.6 s).
# The handshake cost (~0.3-1 s) is the price of real timeouts.
_key_cache: dict[str, str] = {}     # key filename -> key contents (hits only;
                                    # a miss is never cached, so creating a
                                    # key file while the server runs works)


def validate_role(role) -> str:
    """Normalise a role to the allowlist; unknown / blank / non-string
    means the default role (desktop, mobile, tick queue)."""
    if isinstance(role, str) and role.strip().lower() in ROLES:
        return role.strip().lower()
    return DEFAULT_ROLE


def _read_key_file(filename: str) -> str | None:
    """One key file's contents, or None when missing/blank. Successful
    reads are cached per filename; misses are not cached."""
    if filename in _key_cache:
        return _key_cache[filename]
    try:
        with open(os.path.join(DATA_DIR, filename)) as f:
            key = f.read().strip()
    except OSError:
        return None
    if not key:
        return None
    _key_cache[filename] = key
    return key


def get_nim_key(role: str = DEFAULT_ROLE) -> str:
    """The NVIDIA key for a role. Precedence: nim.<role>.key, then
    nim.key. A deployment with only nim.key keeps working unchanged.
    Raises RuntimeError naming the files it looked for when neither
    exists — keys are read lazily (never at import), so a missing key
    can never break startup; it fails on the first NIM call instead."""
    role = validate_role(role)
    if role != DEFAULT_ROLE:
        key = _read_key_file(f"nim.{role}.key")
        if key:
            return key
    key = _read_key_file("nim.key")
    if key:
        return key
    tried = [f"nim.{role}.key", "nim.key"] if role != DEFAULT_ROLE else ["nim.key"]
    raise RuntimeError(
        f"no NVIDIA key found (looked for {', '.join(tried)} in {DATA_DIR}); "
        "mint one at build.nvidia.com")


def nim_usage() -> dict:
    """Per-role NIM call counts this process (for /v1/health or the
    watchdog to read). Returns a copy."""
    return dict(_call_counts)

CATEGORIES = ["idea", "todo", "link", "note", "question", "person", "event"]

# Tool names use underscores only: the OpenAI function-calling spec allows
# only a-z, A-Z, 0-9, underscores and dashes. Dotted names worked with
# DeepSeek but strict providers reject them — MiniMax returns HTTP 400
# 'Function at index 0 has an invalid name: "capture.update"'.
TOOLS = [
    {"type": "function", "function": {
        "name": "capture_update",
        "description": "Record your analysis of the user's thought: a 1-3 sentence expansion and a category.",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string", "description": "1-3 sentence expansion of what the user meant, context and why it matters"},
            "category": {"type": "string", "enum": CATEGORIES},
        }, "required": ["summary", "category"]},
    }},
    {"type": "function", "function": {
        "name": "reminder_create",
        "description": "Create a reminder ONLY if the thought references a time/deadline ('call mom Sunday', 'submit at 6pm', 'before Friday').",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"},
            "due_at": {"type": "string", "description": "ISO 8601 with timezone, e.g. 2026-10-25T18:00:00+08:00"},
        }, "required": ["text", "due_at"]},
    }},
    {"type": "function", "function": {
        "name": "memory_write",
        "description": "Persist a durable fact about the user worth remembering in future conversations (interests, projects, weekly routines). Max ~20 memories.",
        "parameters": {"type": "object", "properties": {
            "key": {"type": "string"}, "value": {"type": "string"},
        }, "required": ["key", "value"]},
    }},
    {"type": "function", "function": {
        "name": "search_web",
        "description": "Search the web when the user asks about something current or something you do not know (news, facts, prices, what happened). Returns titles, URLs and snippets.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "search query, e.g. 'Hong Kong weather today'"},
            "max_results": {"type": "integer", "description": "1-5, default 5"},
        }, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "fetch_url",
        "description": "Fetch a web page the user linked or that search_web returned, and read its text. Use it when the snippets are not enough to answer.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "full http(s) URL to fetch"},
        }, "required": ["url"]},
    }},
    {"type": "function", "function": {
        "name": "reminder_list",
        "description": "List the user's pending reminders (text + due time). Use it when they ask what reminders they have, or what is due.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "reminder_cancel",
        "description": "Cancel pending reminders matching the given text (e.g. 'call mom'). Use it only when the user asks to cancel / delete / drop a reminder.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "words from the reminder to cancel"},
        }, "required": ["text"]},
    }},
    {"type": "function", "function": {
        "name": "memory_search",
        "description": "Search the user's saved memories and past thoughts for a keyword (e.g. 'hiking', 'mom', a project name). Use it when they ask what they said, thought or decided before.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "keyword to search for"},
        }, "required": ["query"]},
    }},
]

READ_TOOLS = ("search_web", "fetch_url", "reminder_list",
              "reminder_cancel", "memory_search")

# One-line instruction per tool, used to build the system prompt for
# exactly the tools sent in this turn (see _select_tools).
TOOL_DOCS = {
    "capture_update": "capture_update — expand the thought: what they meant, the context, why it might matter.",
    "reminder_create": "reminder_create — ONLY when the thought names a time, deadline or occasion.",
    "memory_write": "memory_write — when the thought reveals a durable fact about the user's life, studies, projects or routines.",
    "search_web": "search_web — when the thought asks about something current or unknown (news, facts, what happened). Answer from the results, never invent.",
    "fetch_url": "fetch_url — when a linked page or a search result has the detail the snippets lack.",
    "reminder_list": "reminder_list — when they ask what reminders they have or what is due.",
    "reminder_cancel": "reminder_cancel — ONLY when they ask to cancel or delete a reminder.",
    "memory_search": "memory_search — when they ask what they said, thought or decided before.",
}
_TOOLS_BY_NAME = {t["function"]["name"]: t for t in TOOLS}

# Keyword routing: the free models call tools reliably with 3 tools and
# a short prompt (verified 2026-11-09: Laguna/Bolt called tools in the
# 3-tool test) but ignore them with 8 tools and a long prompt (Ultra,
# Laguna and Bolt all fell back to JSON on /v1/chat with 8 tools).
# So each turn gets only the tools that could apply to this message.
_SEARCH_WORDS = ("news", "latest", "today", "weather", "price", "what is",
                 "what's", "whats", "who is", "how many", "how much",
                 "happened", "http://", "https://")
_REMINDER_WORDS = ("reminder", "remind me", "reminders")
_RECALL_WORDS = ("what did i", "did i say", "remember", "said before",
                 "thought about", "earlier", "last week", "yesterday")


def _select_tools(content: str) -> list:
    """Tools for one capture: the 3 write tools always, plus the read
    tools whose keywords appear in the message. At most 5 tools, so the
    prompt stays short enough for the small free models to actually
    call them."""
    text = (content or "").lower()
    names = ["capture_update", "reminder_create", "memory_write"]
    if any(w in text for w in _SEARCH_WORDS):
        names += ["search_web"]
        if "http://" in text or "https://" in text:
            names.append("fetch_url")
    if any(w in text for w in _REMINDER_WORDS):
        names += ["reminder_list", "reminder_cancel"]
    if any(w in text for w in _RECALL_WORDS):
        names.append("memory_search")
    seen, out = set(), []
    for n in names[:5]:
        if n not in seen:
            seen.add(n)
            out.append(_TOOLS_BY_NAME[n])
    return out


def _db():
    conn = sqlite3.connect(os.path.join(DATA_DIR, "sync.db"), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _rate_limit_wait():
    """Space NIM call starts at least MIN_CALL_GAP_S apart, globally
    per key across processes. Holds the file lock while sleeping (at
    most the gap) so two processes cannot both pass the check, then
    stamps the start time. Any file failure falls back to the
    in-process limiter."""
    global _last_call_global
    try:
        with open(os.path.join(DATA_DIR, ".nim-rate.lock"), "a+") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            stamp_path = os.path.join(DATA_DIR, ".nim-last-call")
            try:
                last = float(open(stamp_path).read().strip())
            except (OSError, ValueError):
                last = 0.0
            wait = MIN_CALL_GAP_S - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            with open(stamp_path, "w") as f:
                f.write(str(time.time()))
        return
    except OSError:
        pass
    with _rate_lock:
        wait = MIN_CALL_GAP_S - (time.time() - _last_call_global)
        if wait > 0:
            time.sleep(wait)
        _last_call_global = time.time()


def _nim_post(body: dict, headers: dict, timeout: int) -> dict:
    """One POST to the NIM endpoint on a fresh connection carrying
    this call's timeout. Raises urllib.error.HTTPError on a non-200
    status (so _is_retryable keeps working on .code, and 429 handling
    can read Retry-After from .headers) and the underlying connection
    error on a transport failure. No replay retry: a failed POST may
    already have reached NVIDIA."""
    payload = json.dumps(body).encode()
    conn = http.client.HTTPSConnection("integrate.api.nvidia.com",
                                       timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions",
                     body=payload, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
    finally:
        conn.close()
    if resp.status == 200:
        return json.loads(data.decode())
    raise urllib.error.HTTPError(
        NIM_URL, resp.status, resp.reason,
        dict(resp.getheaders()), io.BytesIO(data))


def _retry_after_s(exc) -> float | None:
    """Retry-After seconds from a 429, or None. Headers arrive as a
    dict from _nim_post, but accept an email.message too."""
    headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
    if not headers:
        return None
    try:
        value = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def _empty_reply(resp: dict) -> bool:
    """True when a 200 reply carries nothing usable: no text content
    and no tool calls. Reasoning models that burn the whole
    max_tokens budget thinking return exactly this (finish_reason
    length, content null). A tool-call reply with empty text is a
    success. Truncated but non-empty text is kept, not failed."""
    try:
        msg = resp["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return True
    if msg.get("tool_calls"):
        return False
    return not (msg.get("content") or "").strip()


def _nim_call(messages, tools=None, timeout=30, model=None, role=None,
              max_tokens=450):
    """Single NIM request honoring the global per-key rate limit.
    Returns the response JSON. model overrides the global MODEL for
    this one call; role picks the key file. max_tokens is per task:
    tool, JSON and digest calls pass 300, vision keeps 450.

    Super-VL gets chat_template_kwargs enable_thinking false: it is a
    reasoning model and reasoning tokens count against max_tokens, so
    with thinking on it regularly returns empty content after burning
    the whole budget (measured 2026-12-28: 91 percent of completion
    tokens were reasoning, long task returned 0 chars; thinking off
    returned 2329 chars and correct tool calls in 2 s). Keyed by
    model name, other models are unaffected.

    A 429 retries the same model after Retry-After (or 5 s, 10 s
    backoff): the limit is per key, so a fallback model cannot help.
    Total 429 wait is capped at 30 s so the bot reply window holds;
    past that the 429 propagates and the caller queues its retry.
    Every call logs finish_reason and token usage, with an EMPTY
    marker, so reasoning burn is visible in the journal."""
    role = validate_role(role)
    use_model = model or MODEL
    body = {"model": use_model, "messages": messages,
            "max_tokens": max_tokens, "temperature": 0.3, "stream": False}
    if "nemotron-3.5-super-vl" in use_model:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    headers = {"Authorization": f"Bearer {get_nim_key(role)}",
               "Content-Type": "application/json"}
    waited_429 = 0.0
    for attempt in range(3):
        _rate_limit_wait()
        t0 = time.time()
        try:
            out = _nim_post(body, headers, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            wait = _retry_after_s(e)
            if wait is None:
                wait = 5.0 * (2 ** attempt)
            wait = min(wait, 20.0)
            if waited_429 + wait > 30.0:
                raise
            print(f"NIM 429: role={role} model={use_model} "
                  f"backing off {wait:.1f}s (attempt {attempt + 1})",
                  flush=True)
            time.sleep(wait)
            waited_429 += wait
            continue
        ms = int((time.time() - t0) * 1000)
        _call_counts[role] = _call_counts.get(role, 0) + 1
        choice = (out.get("choices") or [{}])[0]
        usage = out.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        reasoning = details.get("reasoning_tokens",
                                usage.get("reasoning_tokens"))
        msg = choice.get("message") or {}
        chars = len(msg.get("content") or "")
        print(f"NIM call: role={role} model={use_model} "
              f"calls_for_role={_call_counts[role]} ms={ms} "
              f"finish={choice.get('finish_reason')} "
              f"prompt_tokens={usage.get('prompt_tokens')} "
              f"completion_tokens={usage.get('completion_tokens')} "
              f"reasoning_tokens={reasoning} content_chars={chars} "
              f"tool_calls={len(msg.get('tool_calls') or [])}"
              f"{' EMPTY' if _empty_reply(out) else ''}", flush=True)
        return out


# Fallback chain (issue #23): models proven to answer on the free tier,
# fastest and best tool-callers first (measured 2026-11-09: Laguna 0.2 s,
# Bolt 0.3 s, MiniMax 0.6-2.8 s; DeepSeek, Mistral, GLM, Gemma, GPT-OSS
# and Llama 90B all timed out at 60 s). The configured model is tried
# first; fallbacks run only on timeout / connection failure / 5xx —
# never on 400 (a bad request is a bug in our payload, not the model)
# or 429 (the rate limit is per account, shared by every model).
FALLBACK_MODELS = [m.strip() for m in os.environ.get(
    "PERIHEL_MODEL_FALLBACKS",
    "poolside/laguna-xs-2.1,nvidia/nemotron-3.5-bolt-e4b,"
    "minimaxai/minimax-m3.1-flash").split(",") if m.strip()]


# Dead-model cache: a model that just timed out / 5xx'd is skipped for
# 10 minutes. Without it, one dead configured model costs 30 s on EVERY
# call in a capture — the live DeepSeek test took 71 s (tool turn timed
# out, then the JSON fallback turn timed out again) against the bot's
# 90 s reply window. A model that recovers is tried again after the TTL.
_DEAD_TTL_S = 600
_dead_until: dict[str, float] = {}


def _fallback_chain(model):
    chain = [model or MODEL]
    chain += [m for m in FALLBACK_MODELS if m not in chain]
    now = time.time()
    live = [m for m in chain if _dead_until.get(m, 0) <= now]
    return live or chain[:1]


def _is_retryable(exc) -> bool:
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        # 404/410: the model id is wrong or retired (the old default
        # llama-3.2-11b-vision-instruct 410s) — a fallback may answer.
        # 400: bad payload, our bug. 401/403: bad key, same for every
        # model. 429: per-account limit, shared by every model.
        return exc.code >= 500 or exc.code in (404, 410)
    return isinstance(exc, (TimeoutError, urllib.error.URLError,
                            ConnectionError, OSError))


def nim_call_fallback(messages, tools=None, timeout=30, model=None,
                      role=None, max_attempts: int = 3, max_tokens=450):
    """_nim_call with a model fallback chain. Returns (response,
    model_used). Tries the configured model first, then each fallback
    once, on retryable failures only. Raises the last exception when
    every tried model fails, so callers keep their queued-retry /
    error paths. max_attempts caps the chain (vision turns pass 2:
    a 60 s timeout per model would otherwise take minutes)."""
    last_exc = None
    for m in _fallback_chain(model)[:max_attempts]:
        try:
            resp = _nim_call(messages, tools=tools, timeout=timeout,
                             model=m, role=role, max_tokens=max_tokens)
            if _empty_reply(resp):
                # HTTP 200 but nothing usable (reasoning burn). Count
                # it as a model failure so the chain falls back
                # instead of saving an empty success.
                raise ValueError(f"{m} returned empty content")
            return resp, m
        except Exception as e:
            last_exc = e
            # Empty-content ValueError from the check above is a model
            # failure, retryable like a timeout.
            if not _is_retryable(e) and not (
                    isinstance(e, ValueError)
                    and "empty content" in str(e)):
                raise
            _dead_until[m] = time.time() + _DEAD_TTL_S
            print(f"NIM fallback: {m} failed ({str(e)[:60]}), "
                  f"trying next model", flush=True)
    raise last_exc


JSON_INSTRUCTION = ("Reply with ONLY minified JSON, no prose: "
                    f'{{"summary": str, "category": one of {CATEGORIES}, '
                    '"reminders": [{"text": str, "due_at": iso}] or [], '
                    '"memories": [{"key": str, "value": str}] or []}}')


# ---------------- Gemini fallback (Google AI Studio, free tier) --------

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODEL = os.environ.get("PERIHEL_GEMINI_MODEL", "gemini-3.6-flash")
# gemini-3.6-flash is the newest Flash model verified working on the
# free-tier key (2026-11-16 00:00); 3.8-flash 503s/timeouts, 2.5-pro
# and 2.5-flash-lite 404. Free tier is 20 requests/day per project
# for the Flash models, 500/day for Flash-Lite — the digest runs once
# a day and summarises at most 5 items, so a Gemini fallback costs at
# most 5 calls and only on days the whole NIM chain is down.


def _gemini_key() -> str:
    """The Google AI Studio key, read from gemini.key in DATA_DIR
    (root 600, same pattern as nim.key and github.key). Raises
    RuntimeError when the file is missing, so callers can treat
    'no Gemini configured' as a normal skip, not a crash."""
    key = _read_key_file("gemini.key")
    if key:
        return key
    raise RuntimeError(
        f"no Gemini key found (looked for gemini.key in {DATA_DIR}); "
        "create one at aistudio.google.com")


def _gemini_payload(messages: list[dict]) -> dict:
    """OpenAI-style messages -> Gemini generateContent body. System
    becomes systemInstruction; user/assistant become contents with
    roles user/model."""
    system = None
    contents = []
    for m in messages:
        role = m.get("role")
        content = m.get("content") or ""
        if isinstance(content, list):  # vision-style parts: text only
            content = " ".join(
                p.get("text", "") for p in content if p.get("type") == "text")
        if role == "system":
            system = content
        elif role == "assistant":
            contents.append({"role": "model",
                             "parts": [{"text": content}]})
        else:
            contents.append({"role": "user",
                             "parts": [{"text": content}]})
    body = {"contents": contents,
            "generationConfig": {"temperature": 0.3,
                                 "maxOutputTokens": 450}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    return body


def gemini_call(messages, model=None, timeout=30) -> dict:
    """One Gemini generateContent call. Returns a NIM-shaped dict
    ({"choices": [{"message": {"content": text}}]}) so callers work
    unchanged. Raises on any failure (missing key, HTTP error,
    timeout, empty reply) — the caller decides what to do next.
    The key travels in the query string (Google's documented
    placement) and is never logged."""
    use_model = model or GEMINI_MODEL
    body = json.dumps(_gemini_payload(messages)).encode()
    url = (f"{GEMINI_URL}/models/{use_model}:generateContent"
           f"?key={urllib.parse.quote(_gemini_key(), safe='')}")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise urllib.error.HTTPError(
            url.split("?")[0], e.code, e.reason, e.headers,
            io.BytesIO(e.read()))
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"Gemini reply had no text: {str(data)[:120]}")
    if not (text or "").strip():
        raise RuntimeError("Gemini reply was empty")
    print(f"Gemini call: model={use_model} chars={len(text)}", flush=True)
    return {"choices": [{"message": {"content": text.strip()}}]}


def _json_turn(raw_content: str, system_msg: dict, model=None, role=None):
    """Strict-JSON completion (no tools). Returns (summary, category,
    reminders, memories) or (None,...) on failure. A call that returns
    unparseable content (Ultra sometimes answers the JSON turn with
    empty content — seen live 2026-11-09, twice in six captures) is
    retried once on the first fallback model, which answers in <1 s;
    a transport failure is not retried here because
    nim_call_fallback already ran the whole chain. Failures are
    logged with the reason instead of failing silently, so the
    journal shows whether the model or the network gave up."""
    candidates = []
    for m in (model, FALLBACK_MODELS[0] if FALLBACK_MODELS else None):
        if m not in candidates:
            candidates.append(m)
    for attempt_model in candidates:
        try:
            fb, _used = nim_call_fallback([
                {"role": "system", "content": JSON_INSTRUCTION},
                {"role": "user", "content": raw_content},
            ], model=attempt_model, role=role, max_tokens=300)
        except Exception as e:
            print(f"JSON turn call failed (model={attempt_model}): "
                  f"{str(e)[:120]}", flush=True)
            return None, None, [], []
        text = ""
        try:
            text = (fb["choices"][0]["message"]["content"] or "").strip()
            start, end = text.find("{"), text.rfind("}")
            parsed = json.loads(text[start:end + 1])
        except Exception as e:
            print(f"JSON turn unparseable (model={attempt_model}): "
                  f"{str(e)[:80]} text={text[:120]!r}", flush=True)
            continue
        return (parsed.get("summary"),
                parsed.get("category"),
                [(r["text"], _fix_due_at(r["due_at"])) for r in parsed.get("reminders", [])],
                [(m["key"], m["value"]) for m in parsed.get("memories", [])])
    return None, None, [], []


def _process_json(messages, raw_content: str, user_content, model=None,
                  role=None) -> tuple | None:
    """Vision path. NIM vision endpoints hang on system+image turns, so the
    JSON instruction rides in the text part of the single user message."""
    try:
        text_part = user_content[0]["text"] if isinstance(user_content, list) else raw_content
        image_part = user_content[1] if isinstance(user_content, list) else None
        message = [{"role": "user", "content": [
            {"type": "text", "text": JSON_INSTRUCTION + "\n\nUser thought: " + text_part},
            image_part,
        ]}]
        vision_chain = [model or VISION_MODEL]
        vision_chain += [m for m in VISION_FALLBACKS if m not in vision_chain]
        fb = None
        last_exc = None
        for m in vision_chain[:2]:  # 60 s per model keeps the turn under 2 min
            try:
                fb = _nim_call(message, timeout=60, model=m, role=role)
            except Exception as e:
                last_exc = e
                if not _is_retryable(e):
                    raise
                print(f"vision turn: {m} failed ({str(e)[:60]}), "
                      f"trying next model", flush=True)
                continue
            if (fb["choices"][0]["message"].get("content") or "").strip():
                break  # a reasoning model can burn max_tokens and return null
            last_exc = ValueError(f"{m} returned no content")
            print(f"vision turn: {m} returned no content, "
                  f"trying next model", flush=True)
            fb = None
        if fb is None:
            raise last_exc or ValueError("no vision model answered")
        # vision turns queue on the free tier, but 60 s is the fail-fast cap
        text = fb["choices"][0]["message"]["content"].strip()
        start, end = text.find("{"), text.rfind("}")
        parsed = json.loads(text[start:end + 1])
        return (parsed.get("summary"),
                parsed.get("category"),
                [(r["text"], _fix_due_at(r["due_at"])) for r in parsed.get("reminders", [])],
                [(m["key"], m["value"]) for m in parsed.get("memories", [])])
    except Exception as e:
        import traceback
        body = ""
        if isinstance(e, urllib.error.HTTPError):
            try:
                body = e.read().decode()[:300]
            except Exception:
                pass
        print(f"vision turn failed: {e} {body}\n{traceback.format_exc()[-400:]}", flush=True)
        return None


def _fix_due_at(due: str) -> str:
    """Models frequently hallucinate past years ('Friday 5pm' -> 2024-...).
    If the parsed date is in the past, roll it forward to the next plausible
    occurrence (same month/day this year, else next year)."""
    try:
        dt = datetime.fromisoformat(due.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if dt < now:
            try:
                dt = dt.replace(year=now.year)
            except ValueError:  # Feb 29
                dt = dt.replace(year=now.year, day=28)
            if dt < now:
                try:
                    dt = dt.replace(year=now.year + 1)
                except ValueError:
                    dt = dt.replace(year=now.year + 1, day=28)
        return dt.isoformat()
    except (ValueError, TypeError):
        return due


def _memory_block(conn) -> str:
    rows = conn.execute("SELECT key, value FROM memory ORDER BY updated_at DESC LIMIT 20").fetchall()
    if not rows:
        return "(no memories yet)"
    return "\n".join(f"- {r['key']}: {r['value']}" for r in rows)


def _execute_read_tool(fn: str, args: dict, model=None, role=None) -> str | None:
    """Run a read tool and return its result as text for the model, or
    None when fn is not a read tool. Never raises: failures come back as
    a short error string so the model can say so honestly instead of
    the whole capture failing. Web tools are capped so one page cannot
    flood the next model turn."""
    try:
        if fn == "search_web":
            from search import search  # lazy: search.py is a sibling module
            query = (args.get("query") or "").strip()
            if not query:
                return "search failed: empty query"
            try:
                n = int(args.get("max_results") or 5)
            except (TypeError, ValueError):
                n = 5
            results = search(query, max_results=max(1, min(5, n)))
            if not results:
                return f"web search for '{query}' found nothing"
            lines = [f"- {r['title']} ({r['url']}): {r['snippet']}"
                     for r in results]
            return "\n".join(lines)[:2000]
        if fn == "fetch_url":
            from search import fetch
            url = (args.get("url") or "").strip()
            if not url:
                return "fetch failed: empty url"
            return fetch(url, max_chars=4000) or "fetch returned no text"
        if fn == "reminder_list":
            conn = _db()
            try:
                rows = conn.execute(
                    "SELECT text, due_at FROM reminders WHERE status = 'pending' "
                    "ORDER BY due_at LIMIT 10").fetchall()
            finally:
                conn.close()
            if not rows:
                return "no pending reminders"
            return "\n".join(f"- {r['text']} (due {r['due_at']})" for r in rows)
        if fn == "reminder_cancel":
            text = (args.get("text") or "").strip()
            if not text:
                return "cancel failed: empty text"
            conn = _db()
            try:
                cur = conn.execute(
                    "DELETE FROM reminders WHERE status = 'pending' "
                    "AND text LIKE ?", (f"%{text}%",))
                conn.commit()
                n = cur.rowcount
            finally:
                conn.close()
            return f"cancelled {n} reminder(s) matching '{text}'" if n else \
                f"no pending reminder matched '{text}'"
        if fn == "memory_search":
            query = (args.get("query") or "").strip()
            if not query:
                return "search failed: empty query"
            like = f"%{query}%"
            conn = _db()
            try:
                mem = conn.execute(
                    "SELECT key, value FROM memory WHERE key LIKE ? OR value LIKE ? "
                    "LIMIT 10", (like, like)).fetchall()
                caps = conn.execute(
                    "SELECT content, ai_summary, created_at FROM captures "
                    "WHERE deleted = 0 AND (content LIKE ? OR ai_summary LIKE ?) "
                    "ORDER BY created_at DESC LIMIT 5", (like, like)).fetchall()
            finally:
                conn.close()
            lines = [f"memory: {r['key']}: {r['value']}" for r in mem]
            lines += [f"thought ({r['created_at'][:10]}): {r['content'][:120]}"
                      + (f" — {r['ai_summary'][:120]}" if r['ai_summary'] else "")
                      for r in caps]
            return "\n".join(lines)[:2000] if lines else \
                f"nothing found for '{query}'"
    except Exception as e:
        return f"{fn} failed: {str(e)[:120]}"
    return None


SYSTEM_PROMPT = """You are Perihel, the user's thought companion. The user sends raw, fleeting thoughts. Process each one:

{tools}

What you know about the user so far:
{memory}

Current time: {now}

Call your tools now (all applicable ones, in parallel). Do not reply with prose. If you used a search/fetch/list tool, use its results in your next reply — do not ask the user to look it up themselves."""


def _system_prompt(tools: list, conn) -> str:
    """System prompt listing only the tools sent in this turn, so the
    model is never told about a tool it cannot call."""
    doc = "\n".join(f"{i + 1}. {TOOL_DOCS[t['function']['name']]}"
                    for i, t in enumerate(tools))
    return SYSTEM_PROMPT.format(tools=doc, memory=_memory_block(conn),
                                now=now_utc())


def _thumb_from_media(row) -> str | None:
    """Rebuild a vision thumb from the stored media file, so tick retries and
    the retry-AI button can actually see the image (the client thumb only
    rides on the synchronous chat call). Skips files too big for a turn."""
    try:
        media_id = row["media_id"]
    except (IndexError, KeyError):
        return None
    if not media_id:
        return None
    path = os.path.join(DATA_DIR, "media", media_id)
    if not os.path.isfile(path) or os.path.getsize(path) > 4 * 1024 * 1024:
        return None
    mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "webp": "image/webp"}.get(media_id.rsplit(".", 1)[-1].lower())
    if not mime:
        return None
    with open(path, "rb") as f:
        return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"


def process_capture(uuid: str, thumb_data_uri: str | None = None,
                    model: str | None = None, role: str | None = None) -> dict:
    """Run AI over one capture. Writes results, returns {ai_state, reply}.
    thumb_data_uri: optional base64 JPEG the vision model can look at.
    model: optional per-call model override (the Telegram bot passes
    PERIHEL_BOT_MODEL); None means the global MODEL.
    role: optional role for the key file and rate limiter ("bot",
    "worker", "default"); None/unknown means the default role. The
    role does not pick the model — that is the separate `model` arg."""
    conn = _db()
    row = conn.execute(
        "SELECT content, content_type, ai_attempts, media_id FROM captures WHERE uuid = ?",
        (uuid,)).fetchone()
    if row is None:
        conn.close()
        return {"ai_state": "error", "reply": "capture vanished"}

    thumb = thumb_data_uri or _thumb_from_media(row)
    user_content = row["content"]
    if thumb and row["content_type"] in ("image", "video"):
        # vision turn: describe what is attached alongside the user's words
        user_content = [
            {"type": "text", "text": f"{user_content}\n(An image is attached — "
             "factor what you see into the summary and category.)"},
            {"type": "image_url", "image_url": {"url": thumb}},
        ]
    tools = _select_tools(row["content"])
    messages = [
        {"role": "system", "content": _system_prompt(tools, conn)},
        {"role": "user", "content": user_content},
    ]
    conn.close()

    # Vision turns: the vision endpoints reject the `tools` parameter, so
    # images take the strict-JSON path directly instead of tool calling.
    vision = thumb is not None and isinstance(user_content, list)
    if vision:
        parsed = _process_json(messages, row["content"], user_content, model=model,
                               role=role)
        if parsed is None:
            return {"ai_state": "error", "reply": "saved (AI could not process the image — retry available)"}
        summary, category, reminders, memories = parsed
    else:
        # Tool loop, at most 2 turns: write tools finish the turn, read
        # tools run and their results go back for a second turn. The
        # 30 s per-call cap plus the 2 s rate gap keeps a capture under
        # the bot's 90 s reply window.
        summary = category = None
        reminders, memories = [], []
        for _turn in range(2):
            try:
                resp, _used = nim_call_fallback(messages, tools=tools,
                                                model=model, role=role,
                                                max_tokens=300)
                msg = resp["choices"][0]["message"]
            except Exception as e:  # network / 5xx / rate-limit — retry-once later
                if summary:  # a write already landed; do not lose it
                    break
                # Name the model so the reply says which AI was attempted
                # and that it timed out, instead of a bare "hiccup".
                # (nim_call_fallback already tried the fallback chain,
                # so this means every model failed.)
                return {"ai_state": "queued-retry",
                        "reply": f"saved (AI hiccup: {model or MODEL} "
                                 f"(+ fallbacks) — {str(e)[:60]} — will retry)"}
            calls = msg.get("tool_calls") or []
            # Log each turn's tool choice: free models are flaky tool
            # callers, and this is the only way to tell a missed tool
            # from a failed tool from the server journal.
            print(f"AI turn {_turn}: tools="
                  f"{[c['function']['name'] for c in calls]} "
                  f"content={repr((msg.get('content') or '')[:60])}",
                  flush=True)
            if not calls:
                break
            messages.append({"role": "assistant",
                             "content": msg.get("content") or "",
                             "tool_calls": calls})
            read_used = False
            for call in calls:
                fn = call["function"]["name"]
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                except (ValueError, TypeError):
                    args = {}
                # Accept the old dotted names too, in case a model returns them.
                if fn in ("capture_update", "capture.update"):
                    summary, category = args.get("summary"), args.get("category")
                elif fn in ("reminder_create", "reminder.create"):
                    reminders.append((args.get("text", ""), _fix_due_at(args.get("due_at", ""))))
                elif fn in ("memory_write", "memory.write"):
                    memories.append((args.get("key", ""), args.get("value", "")))
                elif fn in READ_TOOLS:
                    read_used = True
                    result = _execute_read_tool(fn, args, model=model, role=role)
                    messages.append({"role": "tool",
                                     "tool_call_id": call.get("id", fn),
                                     "content": result or ""})
            if summary or not read_used:
                break
            # Read tools ran and no summary yet: one more turn so the
            # model can answer from the results. Nudge it to finish —
            # without this the model re-searches instead of answering
            # (seen live on Ultra: turn 2 called search_web again
            # because the first results were poor, and the loop ran
            # out of turns). If that turn fails, the loop's except
            # above breaks to the JSON fallback.
            messages.append({"role": "user", "content": "You have the results above. "
                             "Now call capture_update with your answer "
                             "(summary + category). Do not call search_web, "
                             "fetch_url, reminder_list or memory_search again."})

        if not summary:  # model ignored tools — strict JSON fallback
            summary, category, reminders, memories = _json_turn(row["content"], messages[0],
                                                                model=model, role=role)
            if summary is None:
                return {"ai_state": "error", "reply": "saved (AI could not process this one — retry available)"}

    conn = _db()
    if category not in CATEGORIES:
        category = "note"
    conn.execute(
        "UPDATE captures SET ai_summary = ?, category = ?, ai_state = 'done', "
        "ai_attempts = COALESCE(ai_attempts, 0) + 1, updated_at = ? WHERE uuid = ?",
        (summary, category, now_utc(), uuid))
    due_at = reminders[0][1] if reminders else None
    if due_at:
        conn.execute("UPDATE captures SET due_at = ? WHERE uuid = ?", (due_at, uuid))
    for text, due in reminders:
        conn.execute("INSERT INTO reminders (text, due_at, status, created_at, capture_uuid) "
                     "VALUES (?, ?, 'pending', ?, ?)", (text, due, now_utc(), uuid))
    for key, value in memories:
        conn.execute("INSERT INTO memory (key, value, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                     (key, value, now_utc()))
    conn.commit()
    conn.close()
    return {"ai_state": "done", "reply": summary or "",
            "category": category, "reminders": reminders}
