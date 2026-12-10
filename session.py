"""Per-night state: ordering, the ledger and the decision pipeline.

One :class:`Session` is one simulated night.  Sessions share nothing.  All of a
session's state changes happen while its lock is held, so a rush of requests for
the same account can never spend the same Taka twice.
"""

import asyncio
import json
import logging

from compiler import CompilationError, compile_ruleset, empty_ruleset
from errors import payload_mismatch, stale_seq, unknown_session
from eventspec import MONEY, MONEY_IN
from facts import MISSING
from ruleengine import (
    FactReader,
    reported_fact_names,
    run_rules,
    wants_freeze,
)
from timeutil import hour_key, parse_ts

log = logging.getLogger("night_watch.session")

ACK = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}

#: How long a request may spend waiting for earlier seqs, leaving room inside
#: the 8 s limit for the work that follows.
MAX_WAIT_SECONDS = 6.0


def ack():
    return dict(ACK)


class HistoryEntry:
    """One valid, non-duplicate event that has been processed."""

    __slots__ = ("seq", "type", "event", "ts")

    def __init__(self, seq, event_type, event, ts):
        self.seq = seq
        self.type = event_type
        self.event = event
        self.ts = ts


class Pulse:
    """Wakes every waiter whenever a session's ordering state changes."""

    def __init__(self):
        self._waiters = []

    def new_waiter(self):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._waiters = [item for item in self._waiters if not item.done()]
        self._waiters.append(future)
        return future

    def fire(self):
        waiters, self._waiters = self._waiters, []
        for future in waiters:
            if not future.done():
                future.set_result(None)


class Session:
    def __init__(self, session_id, config):
        self.session_id = session_id
        self.config = config
        self.gap_timeout_ms = config.get("gap_timeout_ms", 1500)
        self.hold_capacity = config.get("hold_capacity_per_hour", 0)

        self.accounts = {}
        for account in config.get("accounts", []):
            self.accounts[account["account_id"]] = {
                "account_id": account["account_id"],
                "customer_id": account.get("customer_id"),
                "balance": account.get("balance", 0),
                "reserved": 0,
                "frozen": False,
            }

        # Ordering.
        self.lock = asyncio.Lock()
        self.pulse = Pulse()
        self.next_seq = 1
        self.processed = {}
        self.payload_keys = {}
        self.given_up = set()
        self.waiting = {}

        # The night's story.
        self.history = []
        self.events_by_seq = {}
        self.holds = {}
        self.hold_counts = {}
        self.confirmed_fraud = set()

        # Rules: not compiled until SESSION_START is processed.
        self.ruleset = empty_ruleset(config.get("rules"))

    # -- ledger ----------------------------------------------------------

    def available(self, account_id):
        account = self.accounts[account_id]
        return account["balance"] - account["reserved"]

    def credit(self, account_id, amount):
        self.accounts[account_id]["balance"] += amount

    def debit(self, account_id, amount):
        self.accounts[account_id]["balance"] -= amount

    def reserve(self, account_id, amount):
        self.accounts[account_id]["reserved"] += amount

    def unreserve(self, account_id, amount):
        self.accounts[account_id]["reserved"] -= amount


# --------------------------------------------------------------------------
# The registry of nights
# --------------------------------------------------------------------------

_sessions = {}
_registry_lock = asyncio.Lock()


async def get_or_create(session_id, event, event_type):
    """Find the night, or start it on its SESSION_START."""
    async with _registry_lock:
        session = _sessions.get(session_id)
        if session is None:
            if event_type != "SESSION_START":
                raise unknown_session()
            session = Session(session_id, event["config"])
            _sessions[session_id] = session
        return session


def known_accounts(session):
    return session.accounts


def reset_all():
    """Only used by the tests."""
    _sessions.clear()


# --------------------------------------------------------------------------
# Taking a seq's turn
# --------------------------------------------------------------------------


async def submit(session, event, event_type, payload_key, request_deadline):
    """Wait for this event's turn in the night, then process it.

    Returns the stored ``(status, body)`` for the seq.
    """
    loop = asyncio.get_running_loop()
    seq = event["seq"]
    gap = max(session.gap_timeout_ms, 0) / 1000.0
    wait_deadline = min(request_deadline - 0.3, loop.time() + MAX_WAIT_SECONDS)

    # Translating a ruleset has no side effects, so it can run while the event
    # waits for its turn: the wait never eats into the compiler's budget.
    precompiled = None
    if event_type in ("SESSION_START", "RULES_UPDATE"):
        raw = (
            (event.get("config") or {}).get("rules")
            if event_type == "SESSION_START"
            else event.get("rules")
        )
        precompiled = asyncio.ensure_future(_compile_guard(raw, request_deadline))

    registered = False
    observed = None
    gap_deadline = None

    try:
        while True:
            async with session.lock:
                if seq in session.processed:
                    if session.payload_keys.get(seq) != payload_key:
                        raise payload_mismatch()
                    return session.processed[seq]
                if seq in session.given_up or seq < session.next_seq:
                    raise stale_seq()

                pending = session.waiting.get(seq)
                if pending is not None and pending[0] != payload_key:
                    raise payload_mismatch()
                if not registered:
                    if pending is None:
                        session.waiting[seq] = [payload_key, 1]
                    else:
                        pending[1] += 1
                    registered = True

                if session.next_seq == seq:
                    result = await process(
                        session, event, event_type, request_deadline, precompiled
                    )
                    session.processed[seq] = result
                    session.payload_keys[seq] = payload_key
                    session.next_seq = seq + 1
                    session.pulse.fire()
                    return result

                now = loop.time()
                if gap_deadline is None or session.next_seq != observed:
                    observed = session.next_seq
                    gap_deadline = now + gap

                # Never give up a seq another request is already holding: it is
                # about to take its turn.
                if session.next_seq not in session.waiting and (
                    now >= gap_deadline or now >= wait_deadline
                ):
                    log.info(
                        "session %s giving up seq %d", session.session_id, session.next_seq
                    )
                    session.given_up.add(session.next_seq)
                    session.next_seq += 1
                    session.pulse.fire()
                    continue

                waiter = session.pulse.new_waiter()
                timeout = min(gap_deadline, wait_deadline) - now
                if timeout <= 0:
                    timeout = 0.02
            try:
                await asyncio.wait_for(waiter, timeout)
            except (asyncio.TimeoutError, TimeoutError):
                pass
    finally:
        if precompiled is not None and not precompiled.done():
            # Let it finish and fill the cache; never let it raise into nowhere.
            precompiled.add_done_callback(lambda task: task.exception())
        if registered:
            async with session.lock:
                pending = session.waiting.get(seq)
                if pending is not None:
                    pending[1] -= 1
                    if pending[1] <= 0:
                        session.waiting.pop(seq, None)


# --------------------------------------------------------------------------
# Processing one event
# --------------------------------------------------------------------------


async def process(session, event, event_type, request_deadline, precompiled=None):
    """Process an event that has reached its turn.  Returns (status, body)."""
    moment = parse_ts(event["ts"])
    entry = HistoryEntry(event["seq"], event_type, event, moment)

    if event_type in MONEY:
        body = _money_event(session, event, event_type, moment)
        _remember(session, entry)
        return 200, body

    status, body = await _other_event(
        session, event, event_type, request_deadline, precompiled
    )
    _remember(session, entry)
    return status, body


def _remember(session, entry):
    session.history.append(entry)
    session.events_by_seq[entry.seq] = entry


async def _other_event(session, event, event_type, request_deadline, precompiled):
    if event_type in ("SESSION_START", "RULES_UPDATE"):
        if event_type == "SESSION_START":
            raw = (event.get("config") or {}).get("rules")
        else:
            raw = event.get("rules")

        if precompiled is None:
            precompiled = asyncio.ensure_future(_compile_guard(raw, request_deadline))
        outcome = await precompiled

        if isinstance(outcome, CompilationError):
            log.warning(
                "session %s %s could not be compiled: %s",
                session.session_id,
                event_type,
                outcome,
            )
            if event_type == "SESSION_START":
                # The night exists with its config and accounts but no rules.
                session.ruleset = empty_ruleset(raw)
            # After a failed RULES_UPDATE the previous ruleset stays in force.
            return 422, {"error": "COMPILATION_FAILED"}

        session.ruleset = outcome
        return 200, ack()

    if event_type == "ANALYST_VERDICT":
        _apply_verdict(session, event)
        return 200, ack()

    return 200, ack()


async def _compile_guard(raw, request_deadline):
    """Compile a ruleset, returning the failure instead of raising it."""
    loop = asyncio.get_running_loop()
    budget = max(1.0, request_deadline - loop.time() - 0.3)
    try:
        return await compile_ruleset(raw or {}, budget=budget)
    except CompilationError as exc:
        return exc
    except Exception as exc:  # pragma: no cover - an unexpected compiler bug
        log.exception("compiler raised unexpectedly")
        return CompilationError(repr(exc))


def _apply_verdict(session, event):
    """Problem Statement 10.4."""
    ref_seq = event["ref_seq"]
    verdict = event["verdict"]
    hold = session.holds.get(ref_seq)

    if hold is not None and hold["open"]:
        account_id = hold["account_id"]
        amount = hold["amount"]
        hold["open"] = False
        session.unreserve(account_id, amount)
        if verdict == "LEGIT":
            session.debit(account_id, amount)
            held_event = hold["event"]
            if held_event.get("rail") == "INTERNAL":
                payee = held_event["counterparty"]["account_id"]
                if payee in session.accounts:
                    session.credit(payee, amount)

    if verdict == "FRAUD":
        referenced = session.events_by_seq.get(ref_seq)
        if referenced is not None and referenced.type == "TRANSFER":
            payee = referenced.event.get("counterparty", {}).get("account_id")
            if isinstance(payee, str):
                session.confirmed_fraud.add(payee)


# --------------------------------------------------------------------------
# The decision pipeline, Problem Statement 10.2
# --------------------------------------------------------------------------


def _money_event(session, event, event_type, moment):
    account_id = event["account_id"]
    amount = event["amount"]

    # Step 1: money coming in.  Credited even into a frozen account.
    if event_type in MONEY_IN:
        session.credit(account_id, amount)
        return _body(
            "APPROVE",
            ["NONE"],
            [],
            [],
            session.available(account_id),
            explanation="APPROVE: %s of %d Taka credited to %s; money coming in is "
            "not checked against the rules." % (event_type, amount, account_id),
        )

    # Step 2: frozen account.
    if session.accounts[account_id]["frozen"]:
        return _body(
            "DECLINE",
            ["ACCOUNT_FROZEN"],
            [],
            [],
            session.available(account_id),
            explanation="DECLINE: account %s is frozen for the rest of the night."
            % account_id,
        )

    # Step 3: funds.
    balance_before = session.available(account_id)
    if balance_before < amount:
        return _body(
            "DECLINE",
            ["INSUFFICIENT_FUNDS"],
            [],
            [],
            balance_before,
            explanation="DECLINE: available balance %d is lower than the amount %d."
            % (balance_before, amount),
        )

    # Step 4: the rule engine.
    context = {
        "balance": balance_before,
        "confirmed_fraud": session.confirmed_fraud,
        "history": session.history,
    }
    reader = FactReader(event, moment, context)
    ruleset = session.ruleset
    decision, reason_codes, matched_ids, matched_rules = run_rules(ruleset, reader)

    # Every fact an enabled rule reads is reported, even where evaluation
    # stopped early.
    facts = {}
    for name in reported_fact_names(ruleset):
        value = reader.get(name)
        facts[name] = None if value is MISSING else value

    note = None

    # Step 5: hold capacity.
    slot = hour_key(moment)
    if decision == "HOLD":
        used = session.hold_counts.get(slot, 0)
        if used >= session.hold_capacity:
            decision = "APPROVE"
            reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
            note = "the rules said HOLD but this hour's analyst capacity was used up"
        else:
            session.hold_counts[slot] = used + 1

    # Step 6: freeze.
    actions = []
    if wants_freeze(matched_rules, decision):
        actions = [{"type": "FREEZE", "account_id": account_id}]
        session.accounts[account_id]["frozen"] = True

    # Step 7: apply the money effect and store.
    if decision == "APPROVE":
        session.debit(account_id, amount)
        if event_type == "TRANSFER" and event.get("rail") == "INTERNAL":
            payee = event["counterparty"]["account_id"]
            if payee in session.accounts:
                session.credit(payee, amount)
    elif decision == "HOLD":
        session.reserve(account_id, amount)
        session.holds[event["seq"]] = {
            "account_id": account_id,
            "amount": amount,
            "event": event,
            "open": True,
        }

    return _body(
        decision,
        reason_codes,
        matched_ids,
        actions,
        session.available(account_id),
        facts=facts,
        explanation=_explain(
            decision, reason_codes, matched_ids, ruleset, facts, actions, note
        ),
    )


def _body(
    decision,
    reason_codes,
    matched_rules,
    actions,
    balance_after,
    facts=None,
    explanation=None,
):
    body = {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": balance_after,
    }
    if facts is not None:
        body["facts"] = facts
    if explanation is not None:
        body["explanation"] = explanation
    return body


def _explain(decision, reason_codes, matched_ids, ruleset, facts, actions, note):
    if matched_ids:
        head = "%s by %s (%s)" % (
            decision,
            ", ".join(matched_ids),
            ", ".join(reason_codes),
        )
    else:
        head = "%s by default (%s)" % (decision, ", ".join(reason_codes))
    if note:
        head += "; %s" % note
    if actions:
        head += "; the account was frozen"
    if facts:
        shown = ", ".join(
            "%s=%s" % (name, json.dumps(value)) for name, value in facts.items()
        )
        head += "; facts: %s" % shown
    return head + "."
