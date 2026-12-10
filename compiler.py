"""Turning the desk's English into compiled rules with the Gemini API.

The whole ruleset is translated in one call, the result is cached by the text of
the ruleset, and 429 / 5xx answers are retried.  A ruleset that cannot be
translated is a 422 COMPILATION_FAILED (Rule Language 1.8); the night goes on
with the previous rules, or with no rules at all after a failed SESSION_START.
"""

import asyncio
import hashlib
import json
import logging
import os
import time

import httpx

from eventspec import DECISIONS, REASONS
from prompt import build_prompt

log = logging.getLogger("night_watch.compiler")

OPERATORS = frozenset(
    {
        "eq",
        "neq",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "not_in",
        "contains_any",
        "is_missing",
    }
)

MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
API_BASE = os.environ.get(
    "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
)
#: Total wall-clock budget for a compilation, well inside the 8 s per request.
BUDGET_SECONDS = float(os.environ.get("COMPILE_BUDGET_S", "6.0"))
MAX_ATTEMPTS = 3  # the first try plus two retries
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "0"))
MAX_NESTING = 5


class CompilationError(Exception):
    """The ruleset could not be turned into rules."""


class Ruleset:
    """A live ruleset: its default, and the compiled enabled rules."""

    __slots__ = ("version", "default_decision", "default_reason", "rules")

    def __init__(self, version, default_decision, default_reason, rules):
        self.version = version
        self.default_decision = default_decision
        self.default_reason = default_reason
        self.rules = rules

    def enabled_rules(self):
        return self.rules


def empty_ruleset(raw):
    """The ruleset of a night whose rules could not be compiled.

    ``default`` is JSON, not English, so it survives a failed compilation.
    """
    default = (raw or {}).get("default") or {}
    return Ruleset(
        (raw or {}).get("version"),
        default.get("decision", "APPROVE"),
        default.get("reason", "NONE"),
        [],
    )


# --------------------------------------------------------------------------
# Validating what the model gave back
# --------------------------------------------------------------------------


def _check_condition(condition, depth=1):
    if depth > MAX_NESTING + 1:
        raise CompilationError("condition nested too deeply")
    if not isinstance(condition, dict):
        raise CompilationError("condition is not an object")

    groups = [key for key in ("all", "any", "not", "fact") if key in condition]
    if len(groups) != 1:
        raise CompilationError("condition must have exactly one of all/any/not/fact")
    key = groups[0]

    if key in ("all", "any"):
        children = condition[key]
        if not isinstance(children, list):
            raise CompilationError("%s must be a list" % key)
        for child in children:
            _check_condition(child, depth + 1)
        return
    if key == "not":
        _check_condition(condition["not"], depth + 1)
        return

    if not isinstance(condition["fact"], str) or not condition["fact"]:
        raise CompilationError("fact must be a non-empty string")
    op = condition.get("op")
    if op not in OPERATORS:
        raise CompilationError("unknown operator %r" % (op,))
    if op in ("in", "not_in", "contains_any") and not isinstance(
        condition.get("value"), list
    ):
        raise CompilationError("%s needs an array value" % op)


def _check_rules(payload, wanted):
    if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
        raise CompilationError('expected {"rules": [...]}')

    by_id = {}
    for item in payload["rules"]:
        if not isinstance(item, dict):
            raise CompilationError("a rule is not an object")
        rule_id = item.get("id")
        if rule_id not in wanted:
            raise CompilationError("unexpected rule id %r" % (rule_id,))
        if rule_id in by_id:
            raise CompilationError("rule %r translated twice" % (rule_id,))

        _check_condition(item.get("when"))

        then = item.get("then")
        if not isinstance(then, dict):
            raise CompilationError("rule %r has no outcome" % (rule_id,))
        if then.get("decision") not in DECISIONS:
            raise CompilationError("rule %r has a bad decision" % (rule_id,))
        if then.get("reason") not in REASONS:
            raise CompilationError("rule %r has a bad reason" % (rule_id,))
        freeze = then.get("freeze", False)
        if not isinstance(freeze, bool):
            raise CompilationError("rule %r has a bad freeze flag" % (rule_id,))
        stop = item.get("stop", False)
        if not isinstance(stop, bool):
            raise CompilationError("rule %r has a bad stop flag" % (rule_id,))

        by_id[rule_id] = {
            "id": rule_id,
            "when": item["when"],
            "then": {
                "decision": then["decision"],
                "reason": then["reason"],
                "freeze": freeze and then["decision"] == "DECLINE",
            },
            "stop": stop,
        }

    missing = [rule_id for rule_id in wanted if rule_id not in by_id]
    if missing:
        raise CompilationError("rules not translated: %s" % ", ".join(missing))
    return by_id


# --------------------------------------------------------------------------
# The Gemini call
# --------------------------------------------------------------------------


def _extract_text(body):
    candidates = body.get("candidates") or []
    if not candidates:
        raise CompilationError("no candidate in the response")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(part.get("text", "") for part in parts).strip()
    if not text:
        raise CompilationError("empty candidate")
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[: -len("```")]
    return text.strip()


async def _ask_gemini(client, api_key, prompt, deadline):
    """One attempt.  Returns the parsed JSON object the model produced."""
    generation = {
        "temperature": 0,
        "responseMimeType": "application/json",
        "candidateCount": 1,
    }
    if THINKING_BUDGET >= 0:
        generation["thinkingConfig"] = {"thinkingBudget": THINKING_BUDGET}

    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        raise CompilationError("out of time before calling the model")

    response = await client.post(
        "%s/models/%s:generateContent" % (API_BASE, MODEL),
        params={"key": api_key},
        json={
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation,
        },
        timeout=remaining,
    )
    if response.status_code == 429 or response.status_code >= 500:
        raise _Retryable("gemini returned %d" % response.status_code)
    if response.status_code != 200:
        raise CompilationError(
            "gemini returned %d: %s" % (response.status_code, response.text[:400])
        )
    try:
        return json.loads(_extract_text(response.json()))
    except json.JSONDecodeError as exc:
        raise _Retryable("model output was not JSON: %s" % exc)


class _Retryable(Exception):
    """A failure worth another attempt inside the budget."""


_client = None
_cache = {}
_in_flight = {}


def get_client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(BUDGET_SECONDS),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _client


async def aclose():
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _cache_key(rules):
    canonical = json.dumps(
        [[rule["id"], rule["text"]] for rule in rules],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _translate(rules, deadline):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise CompilationError("GEMINI_API_KEY is not set")

    wanted = [rule["id"] for rule in rules]
    prompt = build_prompt(rules)
    client = get_client()
    last = None

    for attempt in range(MAX_ATTEMPTS):
        if time.monotonic() >= deadline:
            break
        try:
            payload = await _ask_gemini(client, api_key, prompt, deadline)
            return _check_rules(payload, wanted)
        except _Retryable as exc:
            last = exc
            log.warning("compile attempt %d retryable: %s", attempt + 1, exc)
        except CompilationError as exc:
            last = exc
            log.warning("compile attempt %d failed: %s", attempt + 1, exc)
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            last = exc
            log.warning("compile attempt %d transport error: %s", attempt + 1, exc)
        if attempt + 1 < MAX_ATTEMPTS:
            pause = min(0.3 * (attempt + 1), max(0.0, deadline - time.monotonic()))
            if pause > 0:
                await asyncio.sleep(pause)

    raise CompilationError("could not compile the ruleset: %s" % (last,))


async def compile_ruleset(raw, budget=None):
    """Compile a raw ruleset into a :class:`Ruleset`.

    *budget* is how many seconds the translation may take; it is bounded by the
    8 s this request has in total.  Raises :class:`CompilationError` if the
    English cannot be translated.
    """
    default = raw.get("default") or {}
    enabled = [
        rule
        for rule in raw.get("rules", [])
        if isinstance(rule, dict) and rule.get("enabled") is True
    ]

    compiled = {}
    if enabled:
        key = _cache_key(enabled)
        cached = _cache.get(key)
        if cached is None:
            task = _in_flight.get(key)
            if task is None:
                allowance = BUDGET_SECONDS if budget is None else min(budget, BUDGET_SECONDS)
                deadline = time.monotonic() + allowance
                task = asyncio.create_task(_translate(enabled, deadline))
                _in_flight[key] = task
                try:
                    cached = await task
                    _cache[key] = cached
                finally:
                    _in_flight.pop(key, None)
            else:
                cached = await asyncio.shield(task)
        compiled = cached

    rules = []
    for rule in enabled:
        entry = dict(compiled[rule["id"]])
        entry["priority"] = rule.get("priority", 0)
        rules.append(entry)
    return Ruleset(
        raw.get("version"),
        default.get("decision", "APPROVE"),
        default.get("reason", "NONE"),
        rules,
    )
