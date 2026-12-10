#!/usr/bin/env python3
"""Replay Night 0 against a running Night Watch service and grade the answers.

    python test_night0.py                     # http://localhost:8000
    BASE_URL=https://my-service/ python test_night0.py

Every delivery of Night_Watch_Night_0.json is sent in the order the grader
sends it, honouring the out-of-order waves, and every status and every body
field of the expected answer is compared.  Each comparison is one check, the
way the hidden nights are scored; ``explanation`` is not scored and is only
checked for being a non-empty string where the expected answer has one.

By default the session_id is given a fresh suffix for each run, so the test can
be run again and again against the same server without the night's stored
responses answering for it.  Set NW_EXACT_SESSION=1 to replay the file exactly
as it is; then restart the service before each run.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
NIGHT_FILE = os.environ.get(
    "NIGHT_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "problem",
                 "Night_Watch_Night_0.json"),
)
EXACT_SESSION = os.environ.get("NW_EXACT_SESSION") == "1"
#: The grader staggers an out-of-order wave by at most 100 ms.
STAGGER_MS = float(os.environ.get("NW_STAGGER_MS", "50"))
TIMEOUT_SECONDS = 8.0

GREEN, RED, YELLOW, DIM, RESET = (
    ("\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m")
    if sys.stdout.isatty()
    else ("", "", "", "", "")
)


# --------------------------------------------------------------------------
# Talking to the service
# --------------------------------------------------------------------------


def post_decide(event):
    """Send one event.  Returns (status, body, seconds)."""
    data = json.dumps(event).encode("utf-8")
    request = urllib.request.Request(
        BASE_URL + "/decide",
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


def wait_for_health():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(BASE_URL + "/health", timeout=5) as response:
                body = json.loads(response.read())
                if response.status == 200 and body == {"status": "ok"}:
                    return True
                print("%s/health answered %s %s%s" % (RED, response.status, body, RESET))
                return False
        except Exception:
            time.sleep(1)
    print("%s/health never became ready%s" % (RED, RESET))
    return False


# --------------------------------------------------------------------------
# Grading one answer
# --------------------------------------------------------------------------


class Tally:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.notes = []

    def check(self, ok, label, detail=""):
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.notes.append((label, detail))
        return ok


def grade(delivery, status, body, tally):
    """Compare one answer field by field.  Returns True if every check passed."""
    seq = delivery["event"]["seq"]
    before = tally.failed
    want_status = delivery["status"]
    want_body = delivery.get("body") or {}

    tally.check(
        status == want_status,
        "seq %d status" % seq,
        "expected %s, got %s" % (want_status, status),
    )
    if status != want_status:
        tally.notes.append(("seq %d body" % seq, json.dumps(body)))
        return False
    if not isinstance(body, dict):
        tally.check(False, "seq %d body" % seq, "not a JSON object: %r" % (body,))
        return False

    for field, want in want_body.items():
        if field == "explanation":
            got = body.get("explanation")
            tally.check(
                isinstance(got, str) and got.strip() != "",
                "seq %d explanation" % seq,
                "expected a non-empty string, got %r" % (got,),
            )
            continue
        if field == "facts":
            got_facts = body.get("facts")
            if not isinstance(got_facts, dict):
                tally.check(
                    False, "seq %d facts" % seq, "expected an object, got %r" % (got_facts,)
                )
                continue
            # Every value inside facts is graded separately.
            for name, value in want.items():
                present = name in got_facts
                tally.check(
                    present and got_facts[name] == value,
                    "seq %d facts[%s]" % (seq, name),
                    "expected %r, got %r"
                    % (value, got_facts.get(name, "<absent>")),
                )
            extra = sorted(set(got_facts) - set(want))
            if extra:
                tally.notes.append(
                    ("seq %d facts (not graded)" % seq, "extra names: %s" % ", ".join(extra))
                )
            continue
        got = body.get(field, "<absent>")
        tally.check(
            got == want,
            "seq %d %s" % (seq, field),
            "expected %r, got %r" % (want, got),
        )

    return tally.failed == before


# --------------------------------------------------------------------------
# Replaying the night
# --------------------------------------------------------------------------


def wave_for(delivery, waves, seen):
    """The wave entry a delivery belongs to, or None for the plain stream."""
    kind = delivery.get("wave", "seq")
    if kind == "seq":
        return None
    block = delivery.get("block", 0)
    same_kind = [wave for wave in waves if wave.get("kind") == kind]
    if block < len(same_kind):
        return same_kind[block]
    return same_kind[seen.get(kind, 0)] if same_kind else None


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
        else:
            groups.append((kind, wave_for(delivery, waves, {}), [delivery]))
            current_key = key
    return groups


def order_wave(group, wave):
    """Put a wave's deliveries in the order the grader sends them."""
    deliveries = list(group)
    order = (wave or {}).get("order")
    if not order:
        return deliveries
    position = {seq: index for index, seq in enumerate(order)}
    return sorted(
        deliveries,
        key=lambda item: position.get(item["event"]["seq"], len(order)),
    )


def main():
    try:
        with open(NIGHT_FILE) as handle:
            night = json.load(handle)
    except OSError as exc:
        print("%scannot read %s: %s%s" % (RED, NIGHT_FILE, exc, RESET))
        return 2

    suffix = "" if EXACT_SESSION else "-%s" % uuid.uuid4().hex[:6]
    print("Night %s against %s" % (night.get("night"), BASE_URL))
    if suffix:
        print("%ssession_id gets the suffix %s so the run is repeatable%s"
              % (DIM, suffix, RESET))
    print()

    if not wait_for_health():
        return 1
    print("%sPASS%s  GET /health -> 200 {\"status\":\"ok\"}" % (GREEN, RESET))

    tally = Tally()
    tally.passed += 1  # the health check
    slowest = 0.0
    failed_seqs = []

    def send(delivery, delay=0.0):
        if delay:
            time.sleep(delay)
        event = dict(delivery["event"])
        if suffix:
            event["session_id"] = event["session_id"] + suffix
        return delivery, post_decide(event)

    for kind, wave, group in group_deliveries(night):
        if len(group) == 1 and kind == "seq":
            results = [send(group[0])]
        else:
            ordered = order_wave(group, wave)
            label = ", ".join(str(item["event"]["seq"]) for item in ordered)
            print("%s      sending wave %s as %s%s" % (DIM, kind, label, RESET))
            with ThreadPoolExecutor(max_workers=len(ordered)) as pool:
                futures = [
                    pool.submit(send, delivery, index * STAGGER_MS / 1000.0)
                    for index, delivery in enumerate(ordered)
                ]
                results = [future.result() for future in futures]

        for delivery, (status, body, elapsed) in sorted(
            results, key=lambda item: item[0]["event"]["seq"]
        ):
            slowest = max(slowest, elapsed)
            seq = delivery["event"]["seq"]
            ok = grade(delivery, status, body, tally)
            if elapsed > 8.0:
                ok = tally.check(False, "seq %d timing" % seq,
                                 "took %.2fs, over the 8 s limit" % elapsed)
            mark = "%sPASS%s" % (GREEN, RESET) if ok else "%sFAIL%s" % (RED, RESET)
            if not ok:
                failed_seqs.append(seq)
            print("%s  seq %-3d %-16s %s%5.2fs%s"
                  % (mark, seq, delivery["event"]["type"], DIM, elapsed, RESET))

    print()
    if tally.notes:
        print("Details:")
        for label, detail in tally.notes:
            print("  %s%-28s%s %s" % (YELLOW, label, RESET, detail))
        print()

    total = tally.passed + tally.failed
    print("%d of %d checks passed, slowest answer %.2fs" % (tally.passed, total, slowest))
    if tally.failed:
        print("%sFAIL%s  %d checks failed (seqs: %s)"
              % (RED, RESET, tally.failed,
                 ", ".join(str(seq) for seq in sorted(set(failed_seqs)))))
        return 1
    print("%sPASS%s  every status and every body field matched" % (GREEN, RESET))
    return 0


if __name__ == "__main__":
    sys.exit(main())
