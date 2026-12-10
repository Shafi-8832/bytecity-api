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

#: Groq is the primary provider: an OpenAI-compatible API, fast enough that a
#: whole ruleset is translated in about a second.
GROQ_BASE = os.environ.get("GROQ_API_BASE", "https://api.groq.com/openai/v1")
GROQ_MODELS = (
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
)
#: gpt-oss reasons before answering; "low" keeps a ruleset inside the budget.
GROQ_REASONING_EFFORT = os.environ.get("GROQ_REASONING_EFFORT", "low")

#: Gemini is the fallback.  The model the spec names comes first; the others
#: are there because an API key may not be allowed to use it ("no longer
#: available to new users"), because a model may be overloaded during the
#: night, and because the free tier allows only 20 generateContent requests
#: per day *per model*, so each extra one is another day's worth of headroom.
GEMINI_MODELS = (
    "gemini-2.5-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
)
GEMINI_BASE = os.environ.get(
    "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
)
#: Kept under its old name so GEMINI_MODEL still pins a Gemini model.
DEFAULT_MODELS = GEMINI_MODELS

#: Total wall-clock budget for a compilation, well inside the 8 s per request.
BUDGET_SECONDS = float(os.environ.get("COMPILE_BUDGET_S", "6.0"))
MAX_ATTEMPTS = 3  # the first try plus two retries, per model
#: Backoff before retrying a 429 or a 5xx: short, so it fits in the budget.
BACKOFF_SECONDS = 0.25
#: Thinking has to be off: with it on, a ruleset takes longer than the 8 s a
#: request has.
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "0"))
MAX_NESTING = 5


class CompilationError(Exception):
    """The ruleset could not be turned into rules."""


class _Retryable(CompilationError):
    """A failure worth another attempt inside the budget."""


class _Unavailable(CompilationError):
    """This API key cannot use this model at all."""


#: Models a key turned out not to have, and models that reject the knob that
#: turns their reasoning down.  Both are keyed by (provider, model).
_unavailable = set()
_no_thinking = set()

PROVIDERS = ("groq", "gemini")


def api_key(provider):
    return os.environ.get("GROQ_API_KEY" if provider == "groq" else "GEMINI_API_KEY")


def _chain_for(provider):
    """The models to try for one provider, best first."""
    if provider == "groq":
        configured, catalogue = os.environ.get("GROQ_MODEL"), GROQ_MODELS
    else:
        configured, catalogue = os.environ.get("GEMINI_MODEL"), GEMINI_MODELS

    rest = [model for model in catalogue if model != configured]
    live = [model for model in rest if (provider, model) not in _unavailable]
    # A model that will not turn its reasoning down is too slow for the 8 s a
    # request has, so it drops to the back as a reserve rather than a choice.
    chain = [model for model in live if (provider, model) not in _no_thinking]
    chain += [model for model in live if (provider, model) in _no_thinking]
    if configured:
        chain = [configured] + chain
    return chain


def providers():
    """Every (provider, model) to try, in order: Groq first, Gemini after.

    A provider with no key is skipped entirely.
    """
    chain = []
    for provider in PROVIDERS:
        if not api_key(provider):
            continue
        chain += [(provider, model) for model in _chain_for(provider)]
    if chain:
        return chain
    # No key at all: name one anyway so the failure says something useful.
    return [("groq", GROQ_MODELS[0])]


def models():
    """The model names that would be tried, for logs and tests."""
    return ["%s/%s" % pair for pair in providers()]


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


def _unfence(text):
    """Strip a markdown fence, which a model sometimes adds anyway."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[: -len("```")]
    return text.strip()


def _check_status(response, provider, model):
    """Turn an HTTP status into the right kind of failure."""
    status = response.status_code
    if status == 200:
        return
    if status in (401, 403):
        raise _Unavailable("%s rejected the key for %s" % (provider, model))
    if status == 404:
        raise _Unavailable("%s has no model %s for this key" % (provider, model))
    if status == 429 or status >= 500:
        raise _Retryable("%s/%s returned %d" % (provider, model, status))
    if status == 400 and (provider, model) not in _no_thinking:
        # Some models reject the knob that turns their reasoning down; try
        # again without it.
        _no_thinking.add((provider, model))
        raise _Retryable("%s/%s rejects the reasoning setting" % (provider, model))
    raise CompilationError(
        "%s/%s returned %d: %s" % (provider, model, status, response.text[:300])
    )


async def _ask_groq(client, key, prompt, model, remaining):
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt}],
    }
    if ("groq", model) not in _no_thinking:
        payload["reasoning_effort"] = GROQ_REASONING_EFFORT

    response = await client.post(
        GROQ_BASE + "/chat/completions",
        headers={"Authorization": "Bearer %s" % key},
        json=payload,
        timeout=remaining,
    )
    _check_status(response, "groq", model)

    choices = response.json().get("choices") or []
    if not choices:
        raise _Retryable("groq/%s answered with no choices" % model)
    text = _unfence((choices[0].get("message") or {}).get("content") or "")
    if not text:
        raise _Retryable("groq/%s answered with an empty message" % model)
    return text


async def _ask_gemini(client, key, prompt, model, remaining):
    generation = {
        "temperature": 0,
        "responseMimeType": "application/json",
        "candidateCount": 1,
    }
    if ("gemini", model) not in _no_thinking:
        generation["thinkingConfig"] = {"thinkingBudget": THINKING_BUDGET}

    response = await client.post(
        "%s/models/%s:generateContent" % (GEMINI_BASE, model),
        params={"key": key},
        json={
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation,
        },
        timeout=remaining,
    )
    _check_status(response, "gemini", model)

    candidates = response.json().get("candidates") or []
    if not candidates:
        raise _Retryable("gemini/%s answered with no candidate" % model)
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = _unfence("".join(part.get("text", "") for part in parts))
    if not text:
        raise _Retryable("gemini/%s answered with an empty candidate" % model)
    return text


async def _ask(client, provider, model, prompt, deadline):
    """One attempt against one model.  Returns the JSON the model produced."""
    key = api_key(provider)
    if not key:
        raise _Unavailable("no API key for %s" % provider)

    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        raise CompilationError("out of time before calling the model")

    caller = _ask_groq if provider == "groq" else _ask_gemini
    text = await caller(client, key, prompt, model, remaining)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _Retryable("%s/%s did not answer with JSON: %s" % (provider, model, exc))


_client = None
#: Whole rulesets we have already translated, by the text of all their rules.
_ruleset_cache = {}
#: Single rules, by their text alone.  A rule's text never mentions its own id,
#: so the same sentence always compiles to the same condition and outcome, and a
#: rule the desk repeats on another night never reaches the API again.
_rule_cache = {}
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


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _cache_key(rules):
    """The identity of a set of rules: their ids and their texts."""
    return _digest(
        json.dumps(
            [[rule["id"], rule["text"]] for rule in rules],
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def _text_key(text):
    return _digest(text)


async def _translate(rules, deadline):
    """Translate a set of rules, walking the chain in rounds.

    A failure moves straight to the next model rather than retrying the same
    one: a 429 is usually a token-per-minute bucket, and the next model has a
    bucket of its own, so moving on is both faster and more likely to work than
    waiting.  Once a whole pass has failed, the chain is tried again after a
    short backoff, for as long as the budget lasts.
    """
    wanted = [rule["id"] for rule in rules]
    prompt = build_prompt(rules)
    client = get_client()
    last = None

    if not any(api_key(provider) for provider in PROVIDERS):
        raise CompilationError("no GROQ_API_KEY and no GEMINI_API_KEY")

    for round_index in range(MAX_ATTEMPTS):
        for provider, model in providers():
            if time.monotonic() >= deadline:
                raise CompilationError("ran out of time: %s" % (last,))
            try:
                payload = await _ask(client, provider, model, prompt, deadline)
                return _check_rules(payload, wanted)
            except _Unavailable as exc:
                log.warning("%s", exc)
                _unavailable.add((provider, model))
                last = exc
            except _Retryable as exc:
                last = exc
                log.warning("%s/%s: %s", provider, model, exc)
            except CompilationError as exc:
                # Temperature is 0, so this model would answer the same way.
                last = exc
                log.warning("%s/%s produced an unusable ruleset: %s",
                            provider, model, exc)
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                last = exc
                log.warning("%s/%s transport error: %r", provider, model, exc)

        if round_index + 1 >= MAX_ATTEMPTS:
            break
        pause = min(
            BACKOFF_SECONDS * (round_index + 1),
            max(0.0, deadline - time.monotonic()),
        )
        if pause <= 0:
            break
        await asyncio.sleep(pause)

    raise CompilationError("could not compile the ruleset: %s" % (last,))


async def warm_up():
    """Settle on a usable model before the first night arrives.

    The grader allows 90 s for the first /health, but only 8 s for the
    SESSION_START that follows, so this walks the real translation path once:
    it finds the models this key cannot use, the ones that reject
    thinkingConfig, and the first one that actually answers.
    """
    if not any(api_key(provider) for provider in PROVIDERS):
        log.warning("no GROQ_API_KEY and no GEMINI_API_KEY: every ruleset will "
                    "fail to compile")
        return
    warm = [{
        "id": "WARM-UP",
        "text": "If the amount is 1 Taka or more, approve it with no fraud reason "
                "and keep checking the rest.",
    }]
    try:
        await _translate(warm, time.monotonic() + 45.0)
    except CompilationError as exc:
        log.error("no usable Gemini model found during warm-up: %s", exc)
        return
    live = models()
    log.info("rule compiler warmed up; first model to try is %s",
             live[0] if live else "none")


async def _compile_pending(pending, deadline):
    """Translate the rules whose text we have not seen, filling the rule cache.

    Concurrent requests for the same set of rules share one call.
    """
    key = _cache_key(pending)
    task = _in_flight.get(key)
    mine = task is None
    if mine:
        task = asyncio.ensure_future(_translate(pending, deadline))
        _in_flight[key] = task
    try:
        by_id = await asyncio.shield(task)
    finally:
        if mine:
            _in_flight.pop(key, None)

    for rule in pending:
        entry = by_id.get(rule["id"])
        if entry is not None:
            _rule_cache[_text_key(rule["text"])] = {
                "when": entry["when"],
                "then": entry["then"],
                "stop": entry["stop"],
            }


async def compile_ruleset(raw, budget=None):
    """Compile a raw ruleset into a :class:`Ruleset`.

    Two caches sit in front of the API: the whole ruleset by the text of all
    its rules, and each rule by its own text.  So a ruleset seen before costs
    nothing, and a ruleset that only adds one new rule to familiar ones sends
    just that rule.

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
        ruleset_key = _cache_key(enabled)
        compiled = _ruleset_cache.get(ruleset_key)
        if compiled is None:
            # Only the rules whose text we have never compiled need the model,
            # and a text repeated inside one ruleset is sent once.
            pending = []
            asked = set()
            for rule in enabled:
                text_key = _text_key(rule["text"])
                if text_key in _rule_cache or text_key in asked:
                    continue
                asked.add(text_key)
                pending.append(rule)

            if pending:
                allowance = (
                    BUDGET_SECONDS if budget is None else min(budget, BUDGET_SECONDS)
                )
                await _compile_pending(pending, time.monotonic() + allowance)

            compiled = {}
            for rule in enabled:
                entry = _rule_cache.get(_text_key(rule["text"]))
                if entry is None:  # pragma: no cover - _translate would have raised
                    raise CompilationError("rule %r was not translated" % rule["id"])
                compiled[rule["id"]] = dict(entry, id=rule["id"])
            _ruleset_cache[ruleset_key] = compiled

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
