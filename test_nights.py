#!/usr/bin/env python3
"""Replay the hand-built nights in tests/ against a running service.

    python test_nights.py                   # one after another, over HTTP
    python test_nights.py --parallel        # all at once, to prove isolation
    python test_nights.py --offline         # in-process, no service, no API key
    python test_nights.py tests/night_a_rules.json

Each night in tests/ was written against the specification and every expected
answer was derived by hand; tests/NIGHTS.md shows the derivations.  Unlike
Night 0 these nights use the whole surface: the conventions of Rule Language
1.7, analyst verdicts, hold capacity per Dhaka hour, freezes, duplicates,
out-of-order waves, an event that never arrives, and every 400 and 409.

Each night also carries, under ``compiled``, what every one of its rule texts
must compile to.  ``--offline`` drives the app in-process with those rules
supplied directly, which separates the two questions: whether the engine and
the expected answers agree, and whether the AI turns the English into those
rules.  The default run over HTTP tests both at once.
"""

import asyncio
import glob
import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from nightrunner import (
    Tally,
    fresh_suffix,
    grade,
    group_deliveries,
    order_wave,
    replay,
    report,
    say,
    wait_for_health,
)

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
HERE = os.path.dirname(os.path.abspath(__file__))
STAGGER_MS = float(os.environ.get("NW_STAGGER_MS", "50"))


def load(paths):
    nights = []
    for path in paths:
        with open(path) as handle:
            nights.append((os.path.basename(path), json.load(handle)))
    return nights


# --------------------------------------------------------------------------
# In-process, with each night's own compiled rules instead of the AI
# --------------------------------------------------------------------------


def run_offline(nights):
    """Drive the app directly, handing it the rules the texts must compile to."""
    import compiler

    intended = {}
    for _, night in nights:
        intended.update(night.get("compiled") or {})

    async def stub(raw, budget=None):
        rules = []
        for rule in raw.get("rules", []):
            if rule.get("enabled") is not True:
                continue
            if rule["id"] not in intended:
                raise compiler.CompilationError(
                    "the night file does not say what %r compiles to" % rule["id"]
                )
            rules.append(dict(intended[rule["id"]], id=rule["id"],
                              priority=rule.get("priority", 0)))
        default = raw.get("default") or {}
        return compiler.Ruleset(raw.get("version"), default.get("decision", "APPROVE"),
                                default.get("reason", "NONE"), rules)

    compiler.compile_ruleset = stub
    import session as session_module

    session_module.compile_ruleset = stub

    import httpx

    from main import app

    logging.disable(logging.CRITICAL)

    async def play(night, client):
        tally = Tally(night.get("night", "?"))
        seen = {}

        async def send(delivery, delay=0.0):
            pause = delay + delivery.get("delay_ms", 0) / 1000.0
            if pause:
                await asyncio.sleep(pause)
            if "raw_body" in delivery:
                response = await client.post(
                    "/decide", content=delivery["raw_body"].encode("utf-8")
                )
            else:
                response = await client.post("/decide", json=delivery["event"])
            try:
                return response.status_code, response.json()
            except ValueError:
                return response.status_code, None

        index = 0
        for kind, wave, group in group_deliveries(night):
            if kind == "seq":
                results = [(group[0], index, await send(group[0]))]
                index += 1
            else:
                ordered = order_wave(group, wave)
                answers = await asyncio.gather(
                    *[send(delivery, offset * 0.05)
                      for offset, delivery in enumerate(ordered)]
                )
                results = [(delivery, index + offset, answers[offset])
                           for offset, delivery in enumerate(ordered)]
                index += len(ordered)
            for delivery, position, (status, body) in sorted(
                results, key=lambda item: item[1]
            ):
                event = delivery.get("event")
                if isinstance(event, dict):
                    name = "seq %s %s" % (event.get("seq"), event.get("type"))
                else:
                    name = "raw#%d" % position
                seen[name] = seen.get(name, 0) + 1
                if seen[name] > 1:
                    name = "%s (copy %d)" % (name, seen[name])
                ok = grade(delivery, status, body, tally, name)
                say("%s  %s" % ("PASS" if ok else "FAIL", name))
        return tally

    async def run():
        total = Tally("all")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://night-watch", timeout=30
        ) as client:
            for name, night in nights:
                say("\n=== %s  (%s) ===" % (night.get("night", name), name))
                total.absorb(await play(night, client))
        return total

    return asyncio.run(run())


def main(argv):
    parallel = "--parallel" in argv
    offline = "--offline" in argv
    paths = [arg for arg in argv if not arg.startswith("--")]
    if not paths:
        paths = sorted(glob.glob(os.path.join(HERE, "tests", "night_*.json")))
    if not paths:
        say("no night files found")
        return 2

    nights = load(paths)
    if offline:
        say("%d nights in-process, with the rules the texts must compile to"
            % len(nights))
        say("")
        return report(run_offline(nights))

    say("%d nights against %s%s"
        % (len(nights), BASE_URL, ", all at the same time" if parallel else ""))
    if not wait_for_health(BASE_URL):
        return 1

    total = Tally("all")

    def play(item):
        name, night = item
        return replay(night, BASE_URL, suffix=fresh_suffix(),
                      stagger_ms=STAGGER_MS, quiet=parallel)

    if parallel:
        with ThreadPoolExecutor(max_workers=len(nights)) as pool:
            tallies = list(pool.map(play, nights))
        for (name, night), tally in zip(nights, tallies):
            mark = "PASS" if not tally.failed else "FAIL"
            say("%s  %-24s %d checks, slowest %.2fs"
                % (mark, night.get("night", name), tally.passed + tally.failed,
                   tally.slowest))
            total.absorb(tally)
    else:
        for name, night in nights:
            say("\n=== %s  (%s) ===" % (night.get("night", name), name))
            if night.get("notes"):
                say("    %s" % night["notes"])
            total.absorb(play((name, night)))

    say("")
    return report(total)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
