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

from nightrunner import fresh_suffix, replay, report, say, wait_for_health

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
NIGHT_FILE = os.environ.get(
    "NIGHT_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "problem",
                 "Night_Watch_Night_0.json"),
)
EXACT_SESSION = os.environ.get("NW_EXACT_SESSION") == "1"
#: The grader staggers an out-of-order wave by at most 100 ms.
STAGGER_MS = float(os.environ.get("NW_STAGGER_MS", "50"))


def main():
    try:
        with open(NIGHT_FILE) as handle:
            night = json.load(handle)
    except OSError as exc:
        say("cannot read %s: %s" % (NIGHT_FILE, exc))
        return 2

    suffix = "" if EXACT_SESSION else fresh_suffix()
    say("Night %s against %s" % (night.get("night"), BASE_URL))
    if suffix:
        say("session_id gets the suffix %s so the run is repeatable" % suffix)
    say("")

    if not wait_for_health(BASE_URL):
        return 1
    say("PASS  GET /health -> 200 {\"status\":\"ok\"}")

    tally = replay(night, BASE_URL, suffix=suffix, stagger_ms=STAGGER_MS)
    tally.passed += 1  # the health check
    return report(tally)


if __name__ == "__main__":
    sys.exit(main())
