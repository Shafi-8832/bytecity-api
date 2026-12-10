#!/usr/bin/env python3
"""Offline checks on the rule compiler: its retries and its two caches.

    python test_compiler.py

Gemini is replaced by an httpx mock transport, so this needs no network and no
API key.  It checks that 429 and 5xx answers are retried with a short backoff
inside the compile budget, that a hopeless model run still gives up in time,
and that the caches keep repeated rule texts away from the API.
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


class FakeGemini:
    """Answers generateContent, remembering what it was asked and when."""

    def __init__(self, statuses=()):
        #: Statuses to answer before starting to answer properly.
        self.statuses = list(statuses)
        self.calls = []  # (monotonic time, the rule texts in the prompt)

    def handler(self, request):
        prompt = json.loads(request.content)["contents"][0]["parts"][0]["text"]
        # The prompt ends with the input rules, so read them back out of it.
        asked_rules = _input_rules(prompt)
        by_text = {text: name for name, text in TEXTS.items()}
        self.calls.append(
            (time.monotonic(), [by_text.get(text, "?") for _, text in asked_rules])
        )

        if self.statuses:
            status = self.statuses.pop(0)
            return httpx.Response(
                status, json={"error": {"code": status, "message": "try later"}}
            )

        rules = []
        for rule_id, text in asked_rules:
            answer = ANSWERS.get(text)
            if answer is None:
                return httpx.Response(200, json=_wrap('{"rules": []}'))
            rules.append(dict(answer, id=rule_id))
        return httpx.Response(200, json=_wrap(json.dumps({"rules": rules})))

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def _input_rules(prompt):
    """Pull the (id, text) pairs back out of the prompt's input block."""
    marker = "Input rules:\n\n"
    block = prompt[prompt.rindex(marker) + len(marker):]
    block = block[: block.index("\n]") + 2]
    return [(item["id"], item["text"]) for item in json.loads(block)]


def _wrap(text):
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


def install(fake):
    """Point the compiler at the fake, with every cache emptied."""
    compiler._client = fake.client()
    compiler._ruleset_cache.clear()
    compiler._rule_cache.clear()
    compiler._in_flight.clear()
    compiler._unavailable.clear()
    compiler._no_thinking.clear()
    os.environ["GEMINI_API_KEY"] = "test-key"
    os.environ["GEMINI_MODEL"] = "gemini-test"


# --------------------------------------------------------------------------
# Retries
# --------------------------------------------------------------------------


async def test_retry_on_429_and_5xx():
    fake = FakeGemini(statuses=[429, 503])
    install(fake)

    started = time.monotonic()
    result = await compiler.compile_ruleset(ruleset("T1", "T2"))
    elapsed = time.monotonic() - started

    same("a 429 then a 503 then an answer: three calls", len(fake.calls), 3)
    same("both rules come back", [rule["id"] for rule in result.rules],
         ["R-T1", "R-T2"])
    same("the first rule is right", result.rules[0]["then"]["decision"], "DECLINE")
    same("the second rule is right", result.rules[1]["then"]["decision"], "HOLD")

    # 0.25 s after the first failure, 0.5 s after the second.
    gaps = [
        fake.calls[index + 1][0] - fake.calls[index][0]
        for index in range(len(fake.calls) - 1)
    ]
    check("it backs off before retrying", gaps[0] >= 0.2,
          "first gap was %.3fs" % gaps[0])
    check("the backoff grows a little", gaps[1] >= gaps[0],
          "gaps were %s" % ["%.3f" % gap for gap in gaps])
    check("the backoff is short", all(gap < 1.0 for gap in gaps),
          "gaps were %s" % ["%.3f" % gap for gap in gaps])
    check("and it all fits in the budget", elapsed < compiler.BUDGET_SECONDS,
          "took %.2fs of a %.1fs budget" % (elapsed, compiler.BUDGET_SECONDS))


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
          len(fake.calls) <= compiler.MAX_ATTEMPTS * 5,
          "%d calls" % len(fake.calls))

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
    same("both texts were sent", fake.calls[0][1], ["T1", "T2"])

    # A different ruleset: one familiar text, one new one.
    await compiler.compile_ruleset(ruleset("T2", "T3"))
    same("a ruleset with one new rule needs one more call", len(fake.calls), 2)
    same("only the new text was sent", fake.calls[1][1], ["T3"])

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
    same("the text was asked for once", fake.calls[0][1], ["T1"])
    same("both rules are there", [rule["id"] for rule in result.rules],
         ["R-a", "R-b"])


async def test_disabled_rules_never_reach_the_api():
    fake = FakeGemini()
    install(fake)
    mixed = ruleset("T1", "T2")
    mixed["rules"][1]["enabled"] = False
    result = await compiler.compile_ruleset(mixed)
    same("only the enabled text was sent", fake.calls[0][1], ["T1"])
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
        test_retries_give_up_inside_the_budget,
        test_a_5xx_does_not_poison_the_cache,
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
