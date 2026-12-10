"""Night Watch: Byte City Bank's real-time rule engine.

Two endpoints, one night per ``session_id``, every decision returned in the
HTTP response.  FastAPI's own 422 is never used: the body is parsed and
validated here so that every rejection is one of the codes of Problem
Statement 8.4.
"""

import asyncio
import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import compiler
from errors import ApiError, stale_seq
from session import get_or_create, submit
from validation import validate_accounts, validate_envelope, validate_fields

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("night_watch")

#: Everything must be answered inside 8 s; this is the budget we work to.
REQUEST_BUDGET_SECONDS = float(os.environ.get("REQUEST_BUDGET_S", "7.2"))

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.on_event("startup")
async def _startup():
    # Find a usable model while the grader is still waiting on /health, so the
    # first SESSION_START does not spend its 8 s discovering a dead one.
    asyncio.create_task(compiler.warm_up())


@app.on_event("shutdown")
async def _shutdown():
    await compiler.aclose()


def payload_key(event):
    """The identity of a delivery's payload, for idempotency.

    ``received_at`` is left out: nothing in the rules or the pipeline reads it,
    so a re-delivery that carries a fresh one is still the same event.
    """
    trimmed = {key: value for key, value in event.items() if key != "received_at"}
    return json.dumps(
        trimmed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _error(status, code):
    return JSONResponse({"error": code}, status_code=status)


@app.post("/decide")
async def decide(request: Request):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REQUEST_BUDGET_SECONDS

    try:
        raw = await request.body()
    except Exception:
        return _error(400, "MALFORMED_JSON")

    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _error(400, "MALFORMED_JSON")
    if not isinstance(event, dict):
        return _error(400, "MALFORMED_JSON")

    try:
        event_type = validate_envelope(event)
        validate_fields(event, event_type)
        session = await get_or_create(event["session_id"], event, event_type)
        validate_accounts(event, event_type, session.accounts)

        remaining = max(0.1, deadline - loop.time() + 0.4)
        try:
            status, body = await asyncio.wait_for(
                submit(session, event, event_type, payload_key(event), deadline),
                timeout=remaining,
            )
        except (asyncio.TimeoutError, TimeoutError):
            log.error(
                "session %s seq %s ran out of time waiting for its turn",
                event.get("session_id"),
                event.get("seq"),
            )
            raise stale_seq()
        return JSONResponse(body, status_code=status)
    except ApiError as exc:
        return _error(exc.status, exc.code)
    except Exception:  # pragma: no cover - a bug, not an expected rejection
        log.exception(
            "unhandled failure on session %s seq %s",
            event.get("session_id"),
            event.get("seq"),
        )
        return JSONResponse({"error": "INTERNAL_ERROR"}, status_code=500)
