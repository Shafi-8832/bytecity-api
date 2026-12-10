#!/usr/bin/env python3
"""Offline checks on the parts of Night Watch that do not need the AI.

    python test_core.py

It drives the ASGI app in-process with the rule compiler stubbed out, so it
needs no network and no GEMINI_API_KEY, and it checks the feature table and
the operators directly.  test_night0.py is the end-to-end replay.
"""

import asyncio
import copy
import json
import sys
import time
import unicodedata

import httpx

import compiler
import session as session_module
from facts import ALL_KEYWORDS, MISSING, compute_builtin, compute_feature, resolve
from ruleengine import apply_operator, evaluate_condition
from session import HistoryEntry
from timeutil import parse_ts

PASSED = []
FAILED = []

#: Filled per test; the stub hands these back instead of calling Gemini.
COMPILED = {}


def check(label, ok, detail=""):
    if ok:
        PASSED.append(label)
    else:
        FAILED.append((label, detail))
    return ok


def same(label, got, want):
    return check(
        label,
        got == want and type(got) is type(want),
        "expected %r, got %r" % (want, got),
    )


#: A rule whose text is this cannot be compiled, so the 422 path can be tested.
UNCOMPILABLE = "<<cannot be compiled>>"


async def stub_compile(raw, budget=None):
    for rule in raw.get("rules", []):
        if rule.get("enabled") is True and rule.get("text") == UNCOMPILABLE:
            raise compiler.CompilationError("the desk was speaking in riddles")
    rules = []
    for rule in raw.get("rules", []):
        if rule.get("enabled") is not True:
            continue
        entry = dict(COMPILED[rule["id"]])
        entry["priority"] = rule["priority"]
        rules.append(entry)
    default = raw.get("default", {})
    return compiler.Ruleset(
        raw.get("version"), default["decision"], default["reason"], rules
    )


compiler.compile_ruleset = stub_compile
session_module.compile_ruleset = stub_compile

from main import app  # noqa: E402  (after the stub is in place)

CUSTOMER = {
    "id": "C-1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 100,
    "last_active_days": 1,
    "avg_monthly_out": 10000,
    "home_geo": "Dhaka",
}


def session_start(session_id, balance=100000, capacity=5, rules=None, gap=1500):
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": capacity,
            "gap_timeout_ms": gap,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": balance},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 500},
            ],
            "rules": rules
            or {
                "version": "V",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def transfer(session_id, seq, amount, ts, rail="NPSB", first_seen=None, payee="X-9",
             memo=None):
    event = {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": copy.deepcopy(CUSTOMER),
        "account_id": "A-1",
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": payee,
            "bank": "B",
            "name": "N",
            "first_seen": first_seen,
        },
    }
    if memo is not None:
        event["memo"] = memo
    return event


async def post(client, event):
    response = await client.post("/decide", json=event)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


# --------------------------------------------------------------------------
# The HTTP surface
# --------------------------------------------------------------------------


async def test_validation(client):
    response = await client.get("/health")
    check(
        "health",
        (response.status_code, response.json()) == (200, {"status": "ok"}),
        response.text,
    )

    response = await client.post("/decide", content=b"{not json")
    same("malformed json", (response.status_code, response.json()),
         (400, {"error": "MALFORMED_JSON"}))
    response = await client.post("/decide", content=b"[1,2]")
    same("body is not an object", (response.status_code, response.json()),
         (400, {"error": "MALFORMED_JSON"}))

    base_ts = {"ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00"}
    same("missing session_id",
         await post(client, dict(base_ts, seq=1, type="SESSION_END")),
         (400, {"error": "MISSING_FIELD"}))
    same("unknown type",
         await post(client, dict(base_ts, session_id="S-x", seq=1, type="NOPE")),
         (400, {"error": "UNKNOWN_TYPE"}))
    same("malformed timestamp",
         await post(client, {"session_id": "S-x", "seq": 1, "type": "SESSION_END",
                             "ts": "yesterday",
                             "received_at": "2026-12-10T22:00:00+06:00"}),
         (400, {"error": "INVALID_FIELD"}))
    same("seq must be a whole number",
         await post(client, dict(base_ts, session_id="S-x", seq=1.5, type="SESSION_END")),
         (400, {"error": "INVALID_FIELD"}))
    same("no SESSION_START yet",
         await post(client, dict(base_ts, session_id="S-never", seq=2, type="SESSION_END")),
         (400, {"error": "UNKNOWN_SESSION"}))

    status, body = await post(client, session_start("S-A"))
    check("session start acks", (status, body["decision"]) == (200, "ACK"), body)

    ts = "2026-12-10T22:01:00+06:00"
    broken = transfer("S-A", 2, 0, ts)
    same("amount must be positive", await post(client, broken),
         (400, {"error": "INVALID_FIELD"}))
    broken = transfer("S-A", 2, 100, ts)
    broken["amount"] = True
    same("a boolean is not an amount", await post(client, broken),
         (400, {"error": "INVALID_FIELD"}))
    broken = transfer("S-A", 2, 100, ts)
    broken["rail"] = "SWIFT"
    same("unknown rail", await post(client, broken), (400, {"error": "INVALID_FIELD"}))
    broken = transfer("S-A", 2, 100, ts)
    del broken["counterparty"]["first_seen"]
    same("first_seen key is required", await post(client, broken),
         (400, {"error": "MISSING_FIELD"}))
    broken = transfer("S-A", 2, 100, ts)
    broken["customer"]["segment"] = "VIP"
    same("unknown segment", await post(client, broken), (400, {"error": "INVALID_FIELD"}))
    broken = transfer("S-A", 2, 100, ts)
    broken["account_id"] = "A-99"
    same("unknown account", await post(client, broken),
         (400, {"error": "UNKNOWN_ACCOUNT"}))
    broken = transfer("S-A", 2, 100, ts, rail="INTERNAL", payee="A-77")
    same("unknown INTERNAL payee", await post(client, broken),
         (400, {"error": "UNKNOWN_ACCOUNT"}))

    # None of those took seq 2's turn.
    good = transfer("S-A", 2, 1000, ts)
    status, body = await post(client, good)
    check(
        "an invalid event does not take its seq's turn",
        (status, body["decision"], body["balance_after"]) == (200, "APPROVE", 99000),
        body,
    )
    return good


async def test_idempotency(client, good):
    first = await post(client, good)
    same("a duplicate repeats the first answer", await post(client, good), first)

    different = transfer("S-A", 2, 2000, good["ts"])
    same("a different payload under a held seq", await post(client, different),
         (409, {"error": "PAYLOAD_MISMATCH"}))

    redelivered = copy.deepcopy(good)
    redelivered["received_at"] = "2026-12-10T22:09:59+06:00"
    same("a fresh received_at is still the same event",
         await post(client, redelivered), first)


async def test_ordering(client):
    await post(client, session_start("S-B", gap=300))
    started = time.monotonic()
    status, body = await post(client, transfer("S-B", 4, 1000, "2026-12-10T22:04:00+06:00"))
    waited = time.monotonic() - started
    check("seq 4 runs after 2 and 3 are given up",
          (status, body["decision"]) == (200, "APPROVE"), body)
    check("each missing seq got its own gap timeout", 0.5 < waited < 2.0,
          "waited %.2fs for two 300 ms gaps" % waited)
    same("a late copy of a given-up seq",
         await post(client, transfer("S-B", 3, 1000, "2026-12-10T22:03:00+06:00")),
         (409, {"error": "STALE_SEQ"}))
    same("a seq the night moved past",
         await post(client, transfer("S-B", 2, 1000, "2026-12-10T22:02:00+06:00")),
         (409, {"error": "STALE_SEQ"}))

    # An out-of-order pair inside the gap: both answered, applied in seq order.
    await post(client, session_start("S-C"))
    later = transfer("S-C", 3, 1000, "2026-12-10T22:03:00+06:00")
    earlier = transfer("S-C", 2, 2000, "2026-12-10T22:02:00+06:00")
    started = time.monotonic()
    results = await asyncio.gather(
        post(client, later), asyncio.sleep(0.05), post(client, earlier)
    )
    waited = time.monotonic() - started
    check("the seq that arrived first but is later still answers",
          results[0][0] == 200, results[0])
    same("the earlier seq is applied first", results[2][1]["balance_after"], 98000)
    same("the later seq follows it", results[0][1]["balance_after"], 97000)
    check("no waiting once the gap is filled", waited < 1.0, "%.2fs" % waited)

    # A rush of duplicates racing each other gets one answer.
    await post(client, session_start("S-R"))
    event = transfer("S-R", 2, 7000, "2026-12-10T22:02:00+06:00")
    racing = await asyncio.gather(*[post(client, event) for _ in range(5)])
    distinct = {json.dumps(body, sort_keys=True) for _, body in racing}
    check("five racing duplicates give one answer", len(distinct) == 1, distinct)


async def test_concurrency(client):
    """A rush hour on one account must not spend the same Taka twice."""
    await post(client, session_start("S-RUSH", balance=100000, capacity=0))
    events = [
        {
            "session_id": "S-RUSH",
            "seq": index + 2,
            "type": "MFS_CASHOUT",
            "ts": "2026-12-10T22:%02d:00+06:00" % (index + 1),
            "received_at": "2026-12-10T22:%02d:02+06:00" % (index + 1),
            "customer": copy.deepcopy(CUSTOMER),
            "account_id": "A-1",
            "amount": 10000,
            "agent_id": "AG-%d" % index,
            "geo": "Dhaka",
        }
        for index in range(30)
    ]
    shuffled = events[15:] + events[:15]
    results = await asyncio.gather(*[post(client, event) for event in shuffled])
    approved = [body for _, body in results if body["decision"] == "APPROVE"]
    declined = [body for _, body in results if body["decision"] == "DECLINE"]
    same("30 at once: exactly ten 10000 withdrawals fit", len(approved), 10)
    check("the rest are declined for funds",
          all(body["reason_codes"] == ["INSUFFICIENT_FUNDS"] for body in declined),
          {tuple(body["reason_codes"]) for body in declined})
    same("the balance never goes below zero",
         min(body["balance_after"] for _, body in results), 0)


async def test_pipeline(client):
    COMPILED.clear()
    COMPILED["R-D"] = {
        "id": "R-D",
        "when": {"fact": "event.amount", "op": "gte", "value": 50000},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        "stop": True,
    }
    COMPILED["R-H"] = {
        "id": "R-H",
        "when": {"fact": "event.memo", "op": "contains_any", "value": ["urgent"]},
        "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        "stop": True,
    }
    ruleset = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-D", "priority": 10, "enabled": True, "text": "x"},
            {"id": "R-H", "priority": 20, "enabled": True, "text": "y"},
        ],
    }

    await post(client, session_start("S-D", balance=60000, capacity=1, rules=ruleset))
    status, body = await post(
        client, transfer("S-D", 2, 10000, "2026-12-10T22:02:00+06:00", memo="urgent please")
    )
    check("HOLD reserves the amount",
          (body["decision"], body["balance_after"], body["reason_codes"])
          == ("HOLD", 50000, ["SOCIAL_ENGINEERING_SCAM"]), body)
    same("event fields are never echoed into facts", body["facts"], {})

    status, body = await post(
        client, transfer("S-D", 3, 20000, "2026-12-10T22:03:00+06:00", memo="URGENT now")
    )
    check("the hour's hold capacity is used up",
          (body["decision"], body["reason_codes"], body["matched_rules"])
          == ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-H"]), body)
    same("a capacity APPROVE debits", body["balance_after"], 30000)

    # Whether a downgraded HOLD used a slot cannot be seen from outside, because
    # capacity never comes back inside an hour, so check the counter itself.
    from datetime import date

    hour = (date(2026, 12, 10), 22)
    same("only the final HOLD used a slot",
         session_module._sessions["S-D"].hold_counts.get(hour), 1)

    status, body = await post(client, transfer("S-D", 4, 40000, "2026-12-10T22:04:00+06:00"))
    check("funds are checked before the rules",
          (body["decision"], body["reason_codes"], body["matched_rules"], body["actions"])
          == ("DECLINE", ["INSUFFICIENT_FUNDS"], [], []), body)

    verdict = {
        "session_id": "S-D",
        "seq": 5,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
        "ref_seq": 2,
        "verdict": "FRAUD",
    }
    status, body = await post(client, verdict)
    check("a verdict is a plain ACK with no balance",
          (status, body["decision"], "balance_after" not in body) == (200, "ACK", True),
          body)
    status, body = await post(client, transfer("S-D", 6, 1, "2026-12-10T22:06:00+06:00"))
    same("FRAUD released the reservation", body["balance_after"], 39999)

    # A confirmed-fraud payee is remembered for every later transfer to it.
    COMPILED["R-CF"] = {
        "id": "R-CF",
        "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": True,
    }
    update = {
        "session_id": "S-D",
        "seq": 7,
        "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:07:00+06:00",
        "received_at": "2026-12-10T22:07:00+06:00",
        "rules": {
            "version": "V2",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R-CF", "priority": 10, "enabled": True, "text": "z"}],
        },
    }
    await post(client, update)
    status, body = await post(client, transfer("S-D", 8, 10, "2026-12-10T22:08:00+06:00"))
    check("the FRAUD verdict marked the payee",
          (body["decision"], body["matched_rules"], body["facts"])
          == ("DECLINE", ["R-CF"], {"counterparty.confirmed_fraud": True}), body)

    # Freeze, and what a freeze does afterwards.
    await post(client, session_start("S-E", balance=200000, rules=ruleset))
    status, body = await post(client, transfer("S-E", 2, 50000, "2026-12-10T22:02:00+06:00"))
    check("a DECLINE rule with freeze acts",
          (body["decision"], body["actions"])
          == ("DECLINE", [{"type": "FREEZE", "account_id": "A-1"}]), body)
    same("DECLINE changes no money", body["balance_after"], 200000)
    status, body = await post(client, transfer("S-E", 3, 100, "2026-12-10T22:03:00+06:00"))
    check("later money-out is declined at step 2",
          (body["decision"], body["reason_codes"], body["matched_rules"])
          == ("DECLINE", ["ACCOUNT_FROZEN"], []), body)
    salary = {
        "session_id": "S-E",
        "seq": 4,
        "type": "SALARY_CREDIT",
        "ts": "2026-12-10T22:04:00+06:00",
        "received_at": "2026-12-10T22:04:00+06:00",
        "customer": copy.deepcopy(CUSTOMER),
        "account_id": "A-1",
        "amount": 5000,
        "source": "Acme",
    }
    status, body = await post(client, salary)
    check("money in is credited even into a frozen account",
          (body["decision"], body["reason_codes"], body["balance_after"], "facts" not in body)
          == ("APPROVE", ["NONE"], 205000, True), body)

    # A LEGIT verdict captures the hold and credits an INTERNAL payee.
    held = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R-H", "priority": 10, "enabled": True, "text": "y"}],
    }
    await post(client, session_start("S-F", balance=50000, rules=held))
    status, body = await post(
        client,
        transfer("S-F", 2, 9000, "2026-12-10T22:02:00+06:00", rail="INTERNAL",
                 payee="A-2", memo="urgent"),
    )
    check("an INTERNAL hold only reserves",
          (body["decision"], body["balance_after"]) == ("HOLD", 41000), body)
    await post(client, {
        "session_id": "S-F", "seq": 3, "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:03:00+06:00", "received_at": "2026-12-10T22:03:00+06:00",
        "ref_seq": 2, "verdict": "LEGIT",
    })
    status, body = await post(client, transfer("S-F", 4, 1, "2026-12-10T22:04:00+06:00"))
    same("LEGIT turned the reservation into a debit", body["balance_after"], 40999)
    status, body = await post(client, {
        "session_id": "S-F", "seq": 5, "type": "BILL_PAY",
        "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
        "customer": dict(copy.deepcopy(CUSTOMER), id="C-2"), "account_id": "A-2",
        "amount": 9400, "biller_category": "ELECTRICITY",
    })
    same("the INTERNAL payee was credited on LEGIT", body["balance_after"], 100)


async def test_rule_order(client):
    """Priority, then id; stop; the default; and the facts that are reported."""
    COMPILED.clear()
    COMPILED["R-b"] = {
        "id": "R-b",
        "when": {"fact": "f.out_count_10m", "op": "gte", "value": 0},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }
    COMPILED["R-a"] = {
        "id": "R-a",
        "when": {"fact": "txn.geo_is_home", "op": "eq", "value": True},
        "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        "stop": False,
    }
    COMPILED["R-z"] = {
        "id": "R-z",
        "when": {"fact": "account.balance", "op": "gte", "value": 1},
        "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False},
        "stop": True,
    }
    COMPILED["R-never"] = {
        "id": "R-never",
        "when": {"fact": "f.tr_max_60m", "op": "gt", "value": 10 ** 12},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": False,
    }
    rules = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-z", "priority": 20, "enabled": True, "text": "3"},
            {"id": "R-b", "priority": 10, "enabled": True, "text": "2"},
            {"id": "R-a", "priority": 10, "enabled": True, "text": "1"},
            {"id": "R-never", "priority": 30, "enabled": True, "text": "4"},
            {"id": "R-off", "priority": 1, "enabled": False, "text": "off"},
        ],
    }
    await post(client, session_start("S-G", rules=rules))
    status, body = await post(client, transfer("S-G", 2, 100, "2026-12-10T22:02:00+06:00"))
    same("priority first, then id, and stop ends it",
         body["matched_rules"], ["R-a", "R-b", "R-z"])
    same("the worst matched outcome wins", body["decision"], "DECLINE")
    same("NONE drops out when there is a real reason",
         body["reason_codes"], ["MULE_ACTIVITY", "CARD_TESTING"])
    same("a disabled rule's facts are not reported and R-never's are",
         list(body["facts"]),
         ["txn.geo_is_home", "f.out_count_10m", "account.balance", "f.tr_max_60m"])
    same("a rule past the stop still reports its facts",
         body["facts"]["f.tr_max_60m"], None)

    # Nothing matches: the ruleset's default.
    COMPILED["R-b"]["when"] = {"fact": "f.out_count_10m", "op": "gte", "value": 99}
    COMPILED["R-a"]["when"] = {"fact": "txn.geo_is_home", "op": "eq", "value": False}
    COMPILED["R-z"]["when"] = {"fact": "account.balance", "op": "lt", "value": 0}
    default_rules = dict(rules, default={"decision": "HOLD", "reason": "CARD_TESTING"})
    await post(client, session_start("S-H", capacity=9, rules=default_rules))
    status, body = await post(client, transfer("S-H", 2, 100, "2026-12-10T22:02:00+06:00"))
    check("the default is used when nothing matches",
          (body["decision"], body["reason_codes"], body["matched_rules"])
          == ("HOLD", ["CARD_TESTING"], []), body)


async def test_compilation_failure(client):
    """Rule Language 1.8: a 422 takes its seq's turn, and a duplicate repeats it."""
    COMPILED.clear()
    COMPILED["R-H"] = {
        "id": "R-H",
        "when": {"fact": "event.memo", "op": "contains_any", "value": ["urgent"]},
        "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        "stop": True,
    }
    live = {
        "version": "V",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R-H", "priority": 10, "enabled": True, "text": "y"}],
    }
    await post(client, session_start("S-J", capacity=9, rules=live))
    _, body = await post(
        client, transfer("S-J", 2, 1000, "2026-12-10T22:02:00+06:00", memo="urgent")
    )
    same("the ruleset from SESSION_START is live", body["matched_rules"], ["R-H"])

    broken = {
        "session_id": "S-J",
        "seq": 3,
        "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:03:00+06:00",
        "received_at": "2026-12-10T22:03:00+06:00",
        "rules": {
            "version": "V-bad",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R-X", "priority": 10, "enabled": True,
                       "text": UNCOMPILABLE}],
        },
    }
    same("a ruleset that cannot be translated", await post(client, broken),
         (422, {"error": "COMPILATION_FAILED"}))
    same("and a duplicate of it gets the same 422", await post(client, broken),
         (422, {"error": "COMPILATION_FAILED"}))

    # seq 4 is answered at once, which only happens if seq 3 took its turn.
    _, body = await post(
        client, transfer("S-J", 4, 1000, "2026-12-10T22:04:00+06:00", memo="urgent")
    )
    check("after a failed RULES_UPDATE the previous ruleset stays in force",
          (body["decision"], body["matched_rules"]) == ("HOLD", ["R-H"]), body)

    # A SESSION_START that cannot be compiled: the night exists with its config
    # and accounts, but with no rules, so every event takes the default.
    failing = session_start("S-K", capacity=9, rules={
        "version": "V-bad",
        "default": {"decision": "HOLD", "reason": "CARD_TESTING"},
        "rules": [{"id": "R-X", "priority": 10, "enabled": True, "text": UNCOMPILABLE}],
    })
    same("a SESSION_START that cannot be translated", await post(client, failing),
         (422, {"error": "COMPILATION_FAILED"}))
    same("and a duplicate of that", await post(client, failing),
         (422, {"error": "COMPILATION_FAILED"}))
    status, body = await post(
        client, transfer("S-K", 2, 1000, "2026-12-10T22:02:00+06:00")
    )
    check("the night runs on with its accounts and the ruleset's default",
          (status, body["decision"], body["reason_codes"], body["matched_rules"],
           body["balance_after"], body["facts"])
          == (200, "HOLD", ["CARD_TESTING"], [], 99000, {}), body)


async def test_non_money(client):
    """Every non-money event gets the plain ACK."""
    await post(client, session_start("S-I"))
    ts = "2026-12-10T22:%02d:00+06:00"
    events = [
        {"type": "LOGIN", "customer": copy.deepcopy(CUSTOMER), "device_id": "D-1",
         "geo": "Dhaka", "success": False},
        {"type": "SIM_SWAP", "customer": copy.deepcopy(CUSTOMER)},
        {"type": "DEVICE_CHANGE", "customer": copy.deepcopy(CUSTOMER),
         "old_device_id": "D-1", "new_device_id": "D-2"},
        {"type": "PASSWORD_RESET", "customer": copy.deepcopy(CUSTOMER),
         "device_id": "D-2", "method": "SMS_OTP"},
        {"type": "BENEFICIARY_ADD", "customer": copy.deepcopy(CUSTOMER),
         "beneficiary": {"account_id": "X-9", "bank": "B", "name": "N"}},
        {"type": "ANALYST_VERDICT", "ref_seq": 2, "verdict": "LEGIT"},
        {"type": "SESSION_END"},
    ]
    want = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
    for index, extra in enumerate(events):
        event = dict(
            {"session_id": "S-I", "seq": index + 2, "ts": ts % (index + 2),
             "received_at": ts % (index + 2)},
            **extra,
        )
        status, body = await post(client, event)
        check("%s gets the plain ACK" % extra["type"],
              (status, body) == (200, want), (status, body))


async def test_isolation(client):
    """Several nights at once, each with its own ledger."""
    ids = ["S-P%d" % index for index in range(8)]
    await asyncio.gather(*[post(client, session_start(sid)) for sid in ids])

    async def play(session_id):
        balances = []
        for index in range(6):
            _, body = await post(
                client,
                transfer(session_id, index + 2, 5000,
                         "2026-12-10T22:%02d:00+06:00" % (index + 1)),
            )
            balances.append(body["balance_after"])
        return balances

    results = await asyncio.gather(*[play(sid) for sid in ids])
    expected = [95000, 90000, 85000, 80000, 75000, 70000]
    check("eight nights run side by side without touching each other",
          all(balances == expected for balances in results), results)


# --------------------------------------------------------------------------
# The feature table and the operators, checked directly
# --------------------------------------------------------------------------


def event(seq, event_type, ts, **fields):
    base = {"session_id": "S", "seq": seq, "type": event_type, "ts": ts,
            "received_at": ts, "customer": dict(DORMANT)}
    base.update(fields)
    return base


DORMANT = {
    "id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 10,
    "last_active_days": 400, "avg_monthly_out": 30000, "home_geo": "Rajshahi",
}


def history(events):
    return [HistoryEntry(item["seq"], item["type"], item, parse_ts(item["ts"]))
            for item in events]


def test_features():
    now = parse_ts("2026-12-10T23:00:00+06:00")
    payee = {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}
    past = history([
        event(1, "TRANSFER", "2026-12-10T22:30:00+06:00", account_id="A-1", amount=100,
              rail="NPSB", device_id="D-1", geo="Dhaka", counterparty=dict(payee)),
        event(2, "TRANSFER", "2026-12-10T22:50:00+06:00", account_id="A-1", amount=200,
              rail="NPSB", device_id="D-1", geo="Dhaka",
              counterparty={"account_id": "X-2", "bank": "B", "name": "N",
                            "first_seen": "2026-01-01"}),
        event(3, "CARD_TXN", "2026-12-10T22:55:00+06:00", account_id="A-1", amount=50,
              card_id="K-1", entry_mode="POS",
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}),
    ])
    current = event(4, "TRANSFER", "2026-12-10T23:00:00+06:00", account_id="A-1",
                    amount=1000, rail="NPSB", device_id="D-1", geo="Rajshahi",
                    counterparty=dict(payee))

    same("window [t-30, t] includes both ends",
         compute_feature("f.out_count_30m", current, now, past), 3)
    same("a sum excludes the current event",
         compute_feature("f.out_sum_30m", current, now, past), 350)
    same("_inc includes the current event",
         compute_feature("f.out_sum_30m_inc", current, now, past), 1350)
    same("only payees never paid before",
         compute_feature("f.out_new_sum_90m", current, now, past), 100)
    same("a max excludes the current event",
         compute_feature("f.tr_max_60m", current, now, past), 200)
    same("a count with nothing in it is 0",
         compute_feature("f.bills_20m", current, now, past), 0)
    same("a max with nothing in it is missing",
         compute_feature("f.cash_max_45m", current, now, past), MISSING)
    same("no value at the key means missing, not 0",
         compute_feature("f.card_count_10m", current, now, past), MISSING)
    same("minutes since the last outgoing payment",
         compute_feature("f.mins_since_out", current, now, past), 5)
    same("minutes since something that never happened",
         compute_feature("f.mins_since_sim_swap", current, now, past), MISSING)

    senders = history([
        event(1, "TRANSFER", "2026-12-10T22:40:00+06:00", account_id="A-1", amount=1,
              rail="NPSB", device_id="D-1", geo="Dhaka", counterparty=dict(payee)),
        event(2, "TRANSFER", "2026-12-10T22:45:00+06:00", account_id="A-2", amount=1,
              rail="NPSB", device_id="D-2", geo="Dhaka", counterparty=dict(payee)),
    ])
    third = event(3, "TRANSFER", "2026-12-10T23:00:00+06:00", account_id="A-3", amount=1,
                  rail="NPSB", device_id="D-3", geo="Dhaka", counterparty=dict(payee))
    same("payers_60m does not count this event",
         compute_feature("f.payers_60m", third, now, senders), 2)
    same("senders_to_cp_60m counts it",
         compute_feature("f.senders_to_cp_60m", third, now, senders), 3)

    memos = history([
        event(1, "TRANSFER", "2026-12-10T22:40:00+06:00", account_id="A-1", amount=1,
              rail="NPSB", device_id="D-1", geo="Dhaka", memo="bibah",
              counterparty=dict(payee)),
        event(2, "TRANSFER", "2026-12-10T22:50:00+06:00", account_id="A-1", amount=1,
              rail="NPSB", device_id="D-1", geo="Dhaka", counterparty=dict(payee)),
    ])
    same("the latest transfer has no memo, so there is none",
         compute_feature("f.last_memo", current, now, memos), MISSING)

    logins = history([
        event(1, "LOGIN", "2026-12-10T22:20:00+06:00", device_id="D-1", geo="Dhaka",
              success=False),
        event(2, "LOGIN", "2026-12-10T22:40:00+06:00", device_id="D-1", geo="Dhaka",
              success=False),
        event(3, "LOGIN", "2026-12-10T22:45:00+06:00", device_id="D-1", geo="Dhaka",
              success=True),
    ])
    same("failed logins in 45 minutes",
         compute_feature("f.failed_logins_45m", current, now, logins), 2)
    same("failed logins in 30 minutes",
         compute_feature("f.failed_logins_30m", current, now, logins), 1)
    same("minutes since the last successful login",
         compute_feature("f.mins_since_login", current, now, logins), 15)
    same("minutes since the last failed login",
         compute_feature("f.mins_since_fail", current, now, logins), 20)

    context = {"balance": 7777, "confirmed_fraud": {"X-5"}, "history": past}
    same("account.balance", compute_builtin("account.balance", current, now, context), 7777)
    same("txn.hour on the Dhaka clock",
         compute_builtin("txn.hour", current, now, context), 23)
    same("txn.geo_is_home", compute_builtin("txn.geo_is_home", current, now, context), True)
    same("floor(amount x 100 / monthly average)",
         compute_builtin("txn.amount_pct_of_monthly_avg", current, now, context), 3)
    same("a payee never paid before is new",
         compute_builtin("counterparty.is_new", current, now, context), True)
    same("no first_seen, no days",
         compute_builtin("counterparty.first_seen_days", current, now, context), MISSING)
    same("a payee that is not confirmed is false, not missing",
         compute_builtin("counterparty.confirmed_fraud", current, now, context), False)

    known = dict(current, counterparty={"account_id": "X-5", "bank": "B", "name": "N",
                                        "first_seen": "2026-12-01"})
    same("days since the payee was first paid",
         compute_builtin("counterparty.first_seen_days", known, now, context), 9)
    same("a confirmed payee",
         compute_builtin("counterparty.confirmed_fraud", known, now, context), True)

    added = history([event(1, "BENEFICIARY_ADD", "2026-12-10T22:12:30+06:00",
                           beneficiary={"account_id": "X-1", "bank": "B", "name": "N"})])
    same("full minutes since the beneficiary was added",
         compute_builtin("counterparty.mins_since_beneficiary_add", current, now,
                         dict(context, history=added)), 47)

    card = event(5, "CARD_TXN", "2026-12-10T23:00:00+06:00", account_id="A-1", amount=60,
                 card_id="K-1", entry_mode="ONLINE",
                 merchant={"id": "M", "category": "GROCERY", "country": "BD"})
    same("a card payment carries no geo, so geo_is_home is missing",
         compute_builtin("txn.geo_is_home", card, now, context), MISSING)
    same("a payee fact off a transfer is missing",
         compute_builtin("counterparty.is_new", card, now, context), MISSING)
    same("card_max_120m counts this event",
         compute_feature("f.card_max_120m", card, now, past), 60)
    same("card_max_30m does not",
         compute_feature("f.card_max_30m", card, now, past), 50)

    same("a fact the table does not define is missing",
         resolve("f.risk_score_5m", current, now, context), MISSING)
    same("an event field", resolve("event.rail", current, now, context), "NPSB")
    same("an absent event field", resolve("event.memo", current, now, context), MISSING)
    same("a path the table does not list", resolve("event.seq", current, now, context),
         MISSING)
    check("the table has 93 keywords", len(ALL_KEYWORDS) == 93, len(ALL_KEYWORDS))


def test_operators():
    same("a boolean is not the number 1", apply_operator("eq", True, 1), False)
    same("eq on booleans", apply_operator("eq", True, True), True)
    same("strings compare exactly", apply_operator("eq", "BD", "bd"), False)
    same("neq on a type mismatch is false", apply_operator("neq", True, 1), False)
    same("neq on a missing fact is false", apply_operator("neq", MISSING, 1), False)
    same("neq when both are strings", apply_operator("neq", "a", "b"), True)
    same("a boolean is not a number for gte", apply_operator("gte", True, 1), False)
    same("gte on a missing fact", apply_operator("gte", MISSING, 1), False)
    same("gte at the boundary", apply_operator("gte", 5, 5), True)
    same("gt at the boundary", apply_operator("gt", 5, 5), False)
    same("numbers may exceed 32 bits", apply_operator("lt", 2 ** 40, 2 ** 41), True)
    same("in on an empty list is false", apply_operator("in", "a", []), False)
    same("not_in on an empty list is true", apply_operator("not_in", "a", []), True)
    same("not_in on a missing fact is false", apply_operator("not_in", MISSING, []), False)
    same("an element of another type never equals",
         apply_operator("in", 1, [True]), False)
    same("contains_any on an empty list", apply_operator("contains_any", "x", []), False)
    same("contains_any folds case",
         apply_operator("contains_any", "Bibaho KHORCH", ["khorch"]), True)
    same("an empty element matches any present string",
         apply_operator("contains_any", "", [""]), True)
    same("contains_any on a fact that is not a string",
         apply_operator("contains_any", 5, ["5"]), False)
    same("contains_any normalizes to NFC",
         apply_operator("contains_any", unicodedata.normalize("NFD", "café"), ["CAFÉ"]),
         True)
    same("is_missing on a missing fact", apply_operator("is_missing", MISSING, None), True)
    same("an empty string is present", apply_operator("is_missing", "", None), False)
    same("an operator the language has no name for",
         apply_operator("between", 5, [1, 9]), False)

    class Nothing:
        def get(self, name):
            return MISSING

    same("not over a false leaf is true",
         evaluate_condition({"not": {"fact": "f.x", "op": "gte", "value": 1}}, Nothing()),
         True)
    same("an empty all is true", evaluate_condition({"all": []}, Nothing()), True)
    same("an empty any is false", evaluate_condition({"any": []}, Nothing()), False)


# --------------------------------------------------------------------------


async def run_http_tests():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://night-watch", timeout=30
    ) as client:
        good = await test_validation(client)
        await test_idempotency(client, good)
        await test_ordering(client)
        await test_concurrency(client)
        await test_pipeline(client)
        await test_rule_order(client)
        await test_compilation_failure(client)
        await test_non_money(client)
        await test_isolation(client)


def main():
    import logging

    logging.disable(logging.CRITICAL)
    test_features()
    test_operators()
    asyncio.run(run_http_tests())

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
