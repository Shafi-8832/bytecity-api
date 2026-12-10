"""Replay a night file against a running Night Watch service and grade it.

A night file is the format of ``Night_Watch_Night_0.json``: a list of
deliveries, each with the event the grader sends, its wave, and the exact
status and body expected back.  Two fields are added for the nights in
``tests/``, which the grader's own files do not need:

``raw_body``   a string sent as the request body instead of ``event``, so that
              a body which is not valid JSON can be tested at all.
``delay_ms``   wait this long before sending, so a late copy of a dropped
              event really does arrive after its slot was given up.

A seq that is simply absent from the deliveries is an event that was lost.
"""

import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

TIMEOUT_SECONDS = 8.0

GREEN, RED, YELLOW, DIM, RESET = (
    ("\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m")
    if sys.stdout.isatty()
    else ("", "", "", "", "")
)

_print_lock = threading.Lock()


def say(line):
    with _print_lock:
        print(line)
        sys.stdout.flush()


# --------------------------------------------------------------------------
# Talking to the service
# --------------------------------------------------------------------------


def post_decide(base_url, body):
    """Send one body.  Returns (status, parsed body, seconds)."""
    data = body if isinstance(body, bytes) else body.encode("utf-8")
    request = urllib.request.Request(
        base_url + "/decide",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except Exception as exc:
        return None, {"_transport_error": repr(exc)}, time.monotonic() - started
    elapsed = time.monotonic() - started
    try:
        return status, json.loads(raw), elapsed
    except ValueError:
        return status, {"_not_json": raw[:200].decode("utf-8", "replace")}, elapsed


def wait_for_health(base_url, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=5) as response:
                body = json.loads(response.read())
                if response.status == 200 and body == {"status": "ok"}:
                    return True
                say("%s/health answered %s %s%s" % (RED, response.status, body, RESET))
                return False
        except Exception:
            time.sleep(1)
    say("%s/health never became ready%s" % (RED, RESET))
    return False


# --------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------


class Tally:
    def __init__(self, label=""):
        self.label = label
        self.passed = 0
        self.failed = 0
        self.notes = []
        self.failed_seqs = []
        self.slowest = 0.0

    def check(self, ok, name, detail=""):
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.notes.append((name, detail))
        return ok

    def absorb(self, other):
        self.passed += other.passed
        self.failed += other.failed
        self.notes += [("%s %s" % (other.label, name), detail)
                       for name, detail in other.notes]
        self.failed_seqs += ["%s/%s" % (other.label, seq) for seq in other.failed_seqs]
        self.slowest = max(self.slowest, other.slowest)


def grade(delivery, status, body, tally, name):
    """Compare one answer field by field.  Returns True if every check passed."""
    before = tally.failed
    want_status = delivery["status"]
    want_body = delivery.get("body") or {}

    tally.check(status == want_status, "%s status" % name,
                "expected %s, got %s" % (want_status, status))
    if status != want_status:
        tally.notes.append(("%s body" % name, json.dumps(body)))
        return False
    if not isinstance(body, dict):
        tally.check(False, "%s body" % name, "not a JSON object: %r" % (body,))
        return False

    for field, want in want_body.items():
        if field == "explanation":
            got = body.get("explanation")
            tally.check(isinstance(got, str) and got.strip() != "",
                        "%s explanation" % name,
                        "expected a non-empty string, got %r" % (got,))
            continue
        if field == "facts":
            got_facts = body.get("facts")
            if not isinstance(got_facts, dict):
                tally.check(False, "%s facts" % name,
                            "expected an object, got %r" % (got_facts,))
                continue
            for fact_name, value in want.items():
                tally.check(fact_name in got_facts and got_facts[fact_name] == value,
                            "%s facts[%s]" % (name, fact_name),
                            "expected %r, got %r"
                            % (value, got_facts.get(fact_name, "<absent>")))
            extra = sorted(set(got_facts) - set(want))
            if extra:
                tally.check(False, "%s facts" % name,
                            "facts no enabled rule reads: %s" % ", ".join(extra))
            continue
        got = body.get(field, "<absent>")
        tally.check(got == want, "%s %s" % (name, field),
                    "expected %r, got %r" % (want, got))

    # A field the expected answer leaves out must not carry a value.
    for field in ("balance_after",):
        if field not in want_body and body.get(field) is not None:
            tally.check(False, "%s %s" % (name, field),
                        "expected it to be left out, got %r" % (body[field],))

    return tally.failed == before


# --------------------------------------------------------------------------
# Replaying
# --------------------------------------------------------------------------


def group_deliveries(night):
    """Split the deliveries into groups: one delivery, or one wave to burst."""
    waves = night.get("waves", [])
    groups = []
    current_key = None
    for delivery in night["deliveries"]:
        kind = delivery.get("wave", "seq")
        if kind == "seq":
            groups.append(("seq", None, [delivery]))
            current_key = None
            continue
        key = (kind, delivery.get("block", 0))
        if key == current_key:
            groups[-1][2].append(delivery)
            continue
        same_kind = [wave for wave in waves if wave.get("kind") == kind]
        block = delivery.get("block", 0)
        wave = same_kind[block] if block < len(same_kind) else None
        groups.append((kind, wave, [delivery]))
        current_key = key
    return groups


def order_wave(group, wave):
    """Put a wave's deliveries in the order the grader sends them."""
    order = (wave or {}).get("order")
    if not order:
        return list(group)
    position = {seq: index for index, seq in enumerate(order)}
    return sorted(group, key=lambda item: position.get(_seq(item), len(order)))


def _seq(delivery):
    event = delivery.get("event")
    return event.get("seq") if isinstance(event, dict) else None


def _label(delivery, index):
    event = delivery.get("event")
    if not isinstance(event, dict):
        return "raw#%d" % index
    kind = event.get("type", "?")
    return "seq %s %s" % (event.get("seq"), kind)


def replay(night, base_url, suffix="", stagger_ms=50, quiet=False):
    """Play one night.  Returns a :class:`Tally`."""
    tally = Tally(night.get("night", "?"))
    seen_seqs = {}

    def body_for(delivery):
        if "raw_body" in delivery:
            return delivery["raw_body"]
        event = dict(delivery["event"])
        if suffix and isinstance(event.get("session_id"), str):
            event["session_id"] = event["session_id"] + suffix
        return json.dumps(event)

    def send(delivery, index, delay=0.0):
        pause = delay + delivery.get("delay_ms", 0) / 1000.0
        if pause:
            time.sleep(pause)
        return delivery, index, post_decide(base_url, body_for(delivery))

    index = 0
    for kind, wave, group in group_deliveries(night):
        if kind == "seq":
            results = [send(group[0], index)]
            index += 1
        else:
            ordered = order_wave(group, wave)
            if not quiet:
                say("%s      %s wave: %s%s"
                    % (DIM, kind,
                       ", ".join(str(_seq(item)) for item in ordered), RESET))
            with ThreadPoolExecutor(max_workers=len(ordered)) as pool:
                futures = [
                    pool.submit(send, delivery, index + offset,
                                offset * stagger_ms / 1000.0)
                    for offset, delivery in enumerate(ordered)
                ]
                results = [future.result() for future in futures]
            index += len(ordered)

        for delivery, position, (status, body, elapsed) in sorted(
            results, key=lambda item: item[1]
        ):
            tally.slowest = max(tally.slowest, elapsed)
            name = _label(delivery, position)
            seen_seqs[name] = seen_seqs.get(name, 0) + 1
            if seen_seqs[name] > 1:
                name = "%s (copy %d)" % (name, seen_seqs[name])
            ok = grade(delivery, status, body, tally, name)
            if elapsed > 8.0:
                ok = tally.check(False, "%s timing" % name,
                                 "took %.2fs, over the 8 s limit" % elapsed)
            if not ok:
                tally.failed_seqs.append(name)
            if not quiet:
                mark = "%sPASS%s" % (GREEN, RESET) if ok else "%sFAIL%s" % (RED, RESET)
                say("%s  %-30s %s%5.2fs%s" % (mark, name, DIM, elapsed, RESET))

    return tally


def fresh_suffix():
    return "-%s" % uuid.uuid4().hex[:6]


def report(tally):
    if tally.notes:
        say("\nDetails:")
        for name, detail in tally.notes:
            say("  %s%-34s%s %s" % (YELLOW, name, RESET, detail))
    total = tally.passed + tally.failed
    say("\n%d of %d checks passed, slowest answer %.2fs"
        % (tally.passed, total, tally.slowest))
    if tally.failed:
        say("%sFAIL%s  %d checks failed (%s)"
            % (RED, RESET, tally.failed, ", ".join(dict.fromkeys(tally.failed_seqs))))
        return 1
    say("%sPASS%s  every status and every body field matched" % (GREEN, RESET))
    return 0
