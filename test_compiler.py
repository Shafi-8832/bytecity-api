#!/usr/bin/env python3
"""Offline checks on the rule compiler: its providers, retries and caches.

    python test_compiler.py

Both providers are replaced by one httpx mock transport that answers Groq's
OpenAI-compatible shape and Gemini's shape alike, so this needs no network and
no API key.  It checks that 429 and 5xx answers are retried with a short
backoff inside the compile budget, that a hopeless run still gives up in time,
that Groq is tried before Gemini, and that the caches keep repeated rule texts
away from the API.
"""

import asyncio
import json
import os
import sys
import time

import httpx

import compiler

PASSED = []
FAILED = []


def check(label, ok, detail=""):
    if ok:
        PASSED.append(label)
    else:
        FAILED.append((label, detail))
    return ok


def same(label, got, want):
    return check(label, got == want, "expected %r, got %r" % (want, got))


# --------------------------------------------------------------------------
# A stand-in for Gemini
# --------------------------------------------------------------------------

TEXTS = {
    "T1": "If the amount is 50000 Taka or more, decline it as mule activity and "
          "don't check any further rules.",
    "T2": "If the customer's SIM was swapped 60 minutes ago or less, hold it for "
          "the analysts as an account takeover, and keep checking the rest.",
    "T3": "If the merchant's country is none of these: \"BD\", decline it as card "
          "testing and keep checking the rest.",
}

ANSWERS = {
    TEXTS["T1"]: {
        "when": {"fact": "event.amount", "op": "gte", "value": 50000},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": True,
    },
    TEXTS["T2"]: {
        "when": {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
        "stop": False,
    },
    TEXTS["T3"]: {
        "when": {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
        "then": {"decision": "DECLINE", "reason": "CARD_TESTING"},
        "stop": False,
    },
}


class FakeProvider:
    """Answers both providers' endpoints, remembering what it was asked and when."""

    def __init__(self, statuses=()):
        #: Statuses to answer before starting to answer properly.
        self.statuses = list(statuses)
        self.calls = []  # (monotonic time, provider, the rule texts in the prompt)

    def handler(self, request):
        body = json.loads(request.content)
        groq = "/chat/completions" in str(request.url)
        if groq:
            prompt = body["messages"][-1]["content"]
        else:
            prompt = body["contents"][0]["parts"][0]["text"]

        # The prompt ends with the input rules, so read them back out of it.
        asked_rules = _input_rules(prompt)
        by_text = {text: name for name, text in TEXTS.items()}
        self.calls.append((time.monotonic(), "groq" if groq else "gemini",
                           [by_text.get(text, "?") for _, text in asked_rules]))

        if self.statuses:
            status = self.statuses.pop(0)
            return httpx.Response(
                status, json={"error": {"code": status, "message": "try later"}}
            )

        rules = []
        for rule_id, text in asked_rules:
            answer = ANSWERS.get(text)
            if answer is None:
                return httpx.Response(200, json=_wrap('{"rules": []}', groq))
            rules.append(dict(answer, id=rule_id))
        return httpx.Response(
            200, json=_wrap(json.dumps({"rules": rules}), groq)
        )

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def providers_used(self):
        return [call[1] for call in self.calls]


#: The old name, so the tests below read the same either way.
FakeGemini = FakeProvider


def _input_rules(prompt):
    """Pull the (id, text) pairs back out of the prompt's input block."""
    marker = "Input rules:\n\n"
    block = prompt[prompt.rindex(marker) + len(marker):]
    block = block[: block.index("\n]") + 2]
    return [(item["id"], item["text"]) for item in json.loads(block)]


def _wrap(text, groq=True):
    if groq:
        return {"choices": [{"message": {"role": "assistant", "content": text}}]}
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def ruleset(*ids):
    return {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-%s" % name, "priority": 10 * (index + 1), "enabled": True,
             "text": TEXTS[name]}
            for index, name in enumerate(ids)
        ],
    }


ALL_GROQ_MODELS = compiler.GROQ_MODELS


def install(fake, gemini=False, groq_models=None):
    """Point the compiler at the fake, with every cache emptied.

    Groq only by default, so the chain is one model long and the call counts
    below mean what they say.
    """
    compiler._client = fake.client()
    compiler.GROQ_MODELS = (
        ALL_GROQ_MODELS if groq_models is None else tuple(groq_models)
    )
    compiler._ruleset_cache.clear()
    compiler._rule_cache.clear()
    compiler._in_flight.clear()
    compiler._unavailable.clear()
    compiler._no_thinking.clear()
    os.environ["GROQ_API_KEY"] = "test-groq-key"
    os.environ["GROQ_MODEL"] = "groq-test"
    if gemini:
        os.environ["GEMINI_API_KEY"] = "test-gemini-key"
        os.environ["GEMINI_MODEL"] = "gemini-test"
    else:
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GEMINI_MODEL", None)


# --------------------------------------------------------------------------
# Retries
# --------------------------------------------------------------------------


async def test_retry_on_429_and_5xx():
    """A 429 then a 503 then an answer, on a chain only one model long."""
    fake = FakeProvider(statuses=[429, 503])
    install(fake, groq_models=["groq-test"])
    same("the chain is one model long", compiler.models(), ["groq/groq-test"])

    started = time.monotonic()
    result = await compiler.compile_ruleset(ruleset("T1", "T2"))
    elapsed = time.monotonic() - started

    same("a 429 then a 503 then an answer: three calls", len(fake.calls), 3)
    same("both rules come back", [rule["id"] for rule in result.rules],
         ["R-T1", "R-T2"])
    same("the first rule is right", result.rules[0]["then"]["decision"], "DECLINE")
    same("the second rule is right", result.rules[1]["then"]["decision"], "HOLD")

    # With nothing else to move on to, it backs off between passes of the chain.
    gaps = [
        fake.calls[index + 1][0] - fake.calls[index][0]
        for index in range(len(fake.calls) - 1)
    ]
    check("it backs off before trying the chain again", gaps[0] >= 0.2,
          "first gap was %.3fs" % gaps[0])
    check("the backoff grows a little", gaps[1] >= gaps[0],
          "gaps were %s" % ["%.3f" % gap for gap in gaps])
    check("the backoff is short", all(gap < 1.0 for gap in gaps),
          "gaps were %s" % ["%.3f" % gap for gap in gaps])
    check("and it all fits in the budget", elapsed < compiler.BUDGET_SECONDS,
          "took %.2fs of a %.1fs budget" % (elapsed, compiler.BUDGET_SECONDS))


async def test_a_429_moves_to_the_next_model_at_once():
    """A 429 is usually a per-minute token bucket, and the next model has its own."""
    fake = FakeProvider(statuses=[429, 429])
    install(fake, groq_models=["m-one", "m-two", "m-three"])

    started = time.monotonic()
    result = await compiler.compile_ruleset(ruleset("T1"))
    elapsed = time.monotonic() - started

    same("it walked the chain instead of waiting", len(fake.calls), 3)
    same("and the rule compiled", result.rules[0]["id"], "R-T1")
    check("no backoff inside one pass of the chain", elapsed < 0.2,
          "took %.3fs for three models" % elapsed)


async def test_retries_give_up_inside_the_budget():
    """A model that is down everywhere must not blow the 8 s of the request."""
    fake = FakeGemini(statuses=[500] * 200)
    install(fake)

    started = time.monotonic()
    failed = False
    try:
        await compiler.compile_ruleset(ruleset("T1"))
    except compiler.CompilationError:
        failed = True
    elapsed = time.monotonic() - started

    check("a ruleset nobody can translate fails", failed)
    check("it gives up inside the compile budget",
          elapsed <= compiler.BUDGET_SECONDS + 0.5,
          "took %.2fs of a %.1fs budget" % (elapsed, compiler.BUDGET_SECONDS))
    check("it stopped trying rather than hammering the API",
          len(fake.calls) <= compiler.MAX_ATTEMPTS * len(compiler.models()),
          "%d calls over %d models" % (len(fake.calls), len(compiler.models())))

    # A smaller budget must be honoured too.
    fake = FakeGemini(statuses=[503] * 200)
    install(fake)
    started = time.monotonic()
    try:
        await compiler.compile_ruleset(ruleset("T1"), budget=1.0)
    except compiler.CompilationError:
        pass
    elapsed = time.monotonic() - started
    check("a tighter budget is honoured", elapsed <= 1.6,
          "took %.2fs of a 1.0s budget" % elapsed)


async def test_a_5xx_does_not_poison_the_cache():
    fake = FakeGemini(statuses=[503])
    install(fake)
    await compiler.compile_ruleset(ruleset("T1"))
    same("the retry's answer is what got cached", len(compiler._rule_cache), 1)
    before = len(fake.calls)
    await compiler.compile_ruleset(ruleset("T1"))
    same("and the next night costs nothing", len(fake.calls), before)


# --------------------------------------------------------------------------
# The caches
# --------------------------------------------------------------------------


async def test_groq_is_tried_before_gemini():
    """Groq is the primary provider; Gemini is the fallback behind it."""
    fake = FakeProvider()
    install(fake, gemini=True)
    chain = compiler.models()
    check("Groq comes first in the chain",
          chain[0].startswith("groq/") and any(m.startswith("gemini/") for m in chain),
          chain)

    await compiler.compile_ruleset(ruleset("T1"))
    same("the first call goes to Groq", fake.providers_used(), ["groq"])

    # Now make every Groq model refuse the key, and the chain should move on.
    fake = FakeProvider(statuses=[404] * 20)
    install(fake, gemini=True)

    def only_gemini_answers(request):
        if "/chat/completions" in str(request.url):
            return httpx.Response(404, json={"error": {"message": "no such model"}})
        return fake.handler(request)

    compiler._client = httpx.AsyncClient(
        transport=httpx.MockTransport(only_gemini_answers)
    )
    fake.statuses = []
    result = await compiler.compile_ruleset(ruleset("T1"))
    check("Gemini picks it up when Groq has no model",
          "gemini" in fake.providers_used(), fake.providers_used())
    same("and the rule still compiles", result.rules[0]["id"], "R-T1")

    # With no Groq key at all, Groq is not even in the chain.
    os.environ.pop("GROQ_API_KEY", None)
    os.environ["GEMINI_API_KEY"] = "test-gemini-key"
    check("a provider with no key is skipped",
          all(not m.startswith("groq/") for m in compiler.models()),
          compiler.models())
    os.environ["GROQ_API_KEY"] = "test-groq-key"


async def test_whole_ruleset_cache():
    fake = FakeGemini()
    install(fake)
    await compiler.compile_ruleset(ruleset("T1", "T2"))
    same("the first ruleset is translated", len(fake.calls), 1)
    await compiler.compile_ruleset(ruleset("T1", "T2"))
    same("the same ruleset again costs nothing", len(fake.calls), 1)


async def test_per_rule_text_cache():
    fake = FakeGemini()
    install(fake)

    await compiler.compile_ruleset(ruleset("T1", "T2"))
    same("two new rules, one call", len(fake.calls), 1)
    same("both texts were sent", fake.calls[0][2], ["T1", "T2"])

    # A different ruleset: one familiar text, one new one.
    await compiler.compile_ruleset(ruleset("T2", "T3"))
    same("a ruleset with one new rule needs one more call", len(fake.calls), 2)
    same("only the new text was sent", fake.calls[1][2], ["T3"])

    # Every text is now known, in any combination, under any ids.
    result = await compiler.compile_ruleset(ruleset("T3", "T1", "T2"))
    same("a ruleset of familiar rules costs nothing", len(fake.calls), 2)
    same("and it is still compiled in full",
         [rule["id"] for rule in result.rules], ["R-T3", "R-T1", "R-T2"])
    same("with the right outcome for each",
         [rule["then"]["reason"] for rule in result.rules],
         ["CARD_TESTING", "MULE_ACTIVITY", "ACCOUNT_TAKEOVER"])
    same("and the ruleset's priorities",
         [rule["priority"] for rule in result.rules], [10, 20, 30])


async def test_cache_ignores_the_rule_id():
    """A text never mentions its own id, so the same text under a new id hits."""
    fake = FakeGemini()
    install(fake)
    await compiler.compile_ruleset(ruleset("T1"))
    same("one call for the first night", len(fake.calls), 1)

    renamed = {
        "version": "V2",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R-OTHER", "priority": 5, "enabled": True,
                   "text": TEXTS["T1"]}],
    }
    result = await compiler.compile_ruleset(renamed)
    same("the same text under another id costs nothing", len(fake.calls), 1)
    same("and is compiled under the new id", result.rules[0]["id"], "R-OTHER")
    same("with the right condition", result.rules[0]["when"],
         {"fact": "event.amount", "op": "gte", "value": 50000})


async def test_a_text_repeated_inside_one_ruleset_is_sent_once():
    fake = FakeGemini()
    install(fake)
    twice = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-a", "priority": 10, "enabled": True, "text": TEXTS["T1"]},
            {"id": "R-b", "priority": 20, "enabled": True, "text": TEXTS["T1"]},
        ],
    }
    result = await compiler.compile_ruleset(twice)
    same("one call", len(fake.calls), 1)
    same("the text was asked for once", fake.calls[0][2], ["T1"])
    same("both rules are there", [rule["id"] for rule in result.rules],
         ["R-a", "R-b"])


async def test_disabled_rules_never_reach_the_api():
    fake = FakeGemini()
    install(fake)
    mixed = ruleset("T1", "T2")
    mixed["rules"][1]["enabled"] = False
    result = await compiler.compile_ruleset(mixed)
    same("only the enabled text was sent", fake.calls[0][2], ["T1"])
    same("and only the enabled rule is live",
         [rule["id"] for rule in result.rules], ["R-T1"])


async def test_nights_sharing_a_ruleset_share_one_call():
    fake = FakeGemini()
    install(fake)
    results = await asyncio.gather(
        *[compiler.compile_ruleset(ruleset("T1", "T2")) for _ in range(6)]
    )
    same("six nights starting at once make one call", len(fake.calls), 1)
    check("every one of them got the rules",
          all(len(result.rules) == 2 for result in results),
          [len(result.rules) for result in results])


# --------------------------------------------------------------------------


async def run():
    for test in (
        test_retry_on_429_and_5xx,
        test_a_429_moves_to_the_next_model_at_once,
        test_retries_give_up_inside_the_budget,
        test_a_5xx_does_not_poison_the_cache,
        test_groq_is_tried_before_gemini,
        test_whole_ruleset_cache,
        test_per_rule_text_cache,
        test_cache_ignores_the_rule_id,
        test_a_text_repeated_inside_one_ruleset_is_sent_once,
        test_disabled_rules_never_reach_the_api,
        test_nights_sharing_a_ruleset_share_one_call,
    ):
        try:
            await test()
        except Exception as exc:  # pragma: no cover
            FAILED.append((test.__name__, "raised %r" % (exc,)))
    await compiler.aclose()


def main():
    import logging

    logging.disable(logging.CRITICAL)
    asyncio.run(run())

    for label, detail in FAILED:
        print("FAIL  %-55s %s" % (label, detail))
    total = len(PASSED) + len(FAILED)
    if FAILED:
        print("\nFAIL  %d of %d checks failed" % (len(FAILED), total))
        return 1
    print("PASS  all %d checks passed" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
