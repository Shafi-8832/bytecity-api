# Night Watch

Byte City Bank's real-time rule engine for the RUET CSE Fest 2K27 AI Hackathon,
Mission 01. One HTTP service, two endpoints, one simulated night per
`session_id`, every decision returned synchronously in the HTTP response.

The risk desk writes its fraud rules in spoken English and replaces them in the
middle of the night. This service turns each ruleset into exact rules with the
Gemini API, keeps every balance right while a rush of requests hits the same
account, puts a messy delivery stream back in order, and answers inside 8
seconds.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export GROQ_API_KEY=...          # the primary rule compiler
export GEMINI_API_KEY=...        # the fallback; or put both in .env
```

## Run

```bash
.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

**One worker only.** All state lives in memory, so a second worker would be a
second bank with half the night's events. The `Procfile` pins `--workers 1` for
the same reason.

```bash
curl localhost:8000/health
# {"status":"ok"}
```

## Test

```bash
.venv/bin/python test_core.py          # 131 offline checks, no network, no API key
.venv/bin/python test_compiler.py      #  44 offline checks on the compiler
.venv/bin/python test_nights.py --offline   # 331 checks over three hand-built nights
.venv/bin/python test_night0.py        # replays Night 0 against a running service
.venv/bin/python test_nights.py        # replays the three nights against it too
.venv/bin/python test_nights.py --parallel  # ... all at once, to prove isolation
```

`test_night0.py` sends every delivery of `problem/Night_Watch_Night_0.json` in
the order the grader sends it, bursting each out-of-order wave in the wave's own
order with a 50 ms stagger, and compares the status and every field of every
expected body — each value inside `facts` separately, the way the hidden nights
are scored. `explanation` is not scored, so it is only checked for being a
non-empty string.

```
BASE_URL=https://your-service.example.com .venv/bin/python test_night0.py
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `BASE_URL` | `http://localhost:8000` | the service to test |
| `NW_EXACT_SESSION` | unset | replay the file's `session_id` verbatim |
| `NW_STAGGER_MS` | `50` | stagger inside an out-of-order wave |

By default each run rewrites `session_id` with a fresh suffix, so the test can
be run repeatedly against one server. Without that, the second run would be
answered from the first run's stored responses — every check would pass without
testing anything. Set `NW_EXACT_SESSION=1` to replay the file exactly, and
restart the service before each run.

`test_core.py` drives the app in-process with the AI compiler stubbed out, so it
covers the deterministic half — validation codes, ordering and gap timeouts,
idempotency, the ledger and the pipeline, hold capacity, freezes, analyst
verdicts, rule order, the whole feature table and every operator — without
spending API calls.

`test_nights.py` replays three further nights, in `tests/`, written in the same
format against the specification and with every expected answer derived by hand;
`tests/NIGHTS.md` is the derivation, event by event. Between them they stress the
conventions of Rule Language 1.7 (outcome first, a `not` over a nested `any`,
lists, `is_missing`, `contains_any` over Bangla and mixed case, a boolean
compared with the number 1, `neq` and `not_in` on missing facts, a disabled
rule, one feature of each family), the ledger (holds, captures, releases,
INTERNAL credits now and on LEGIT, confirmed-fraud payees, hold capacity per
Dhaka hour, freezes, money arriving into a frozen account) and messy delivery
(duplicates, out-of-order waves, an event that never arrives and its late copy,
and one delivery for each 400 and 409). Each night also records what its rule
texts must compile to, so `--offline` can run it in-process with no API key.

`test_compiler.py` replaces both providers with one httpx mock transport that
answers Groq's OpenAI-compatible shape and Gemini's shape alike, and checks the
compiler itself: that Groq is tried before Gemini and a provider with no key is
skipped, that a 429 moves straight to the next model while a chain with nothing
left to try backs off between passes, that a model which is down everywhere
still gives up inside the compile budget (and inside a tighter one when a
smaller budget is passed), and that the caches keep familiar rule texts away
from the API.

## Tech stack

- **Python 3** with **FastAPI** and **uvicorn** (one worker, in-memory state).
- **httpx** for the Gemini call, so compiling a ruleset for one night never
  blocks another night.
- `asyncio.Lock` plus a wake-up pulse per session for ordering and for the
  ledger. No database: a night is a few hundred events and nothing carries over
  between nights.
- **Groq** (`openai/gpt-oss-120b`) at temperature 0 with JSON output for turning
  the desk's English into compiled rules, with **Gemini** behind it as a
  fallback (see below).

### Layout

| File | What is in it |
| --- | --- |
| `main.py` | the two endpoints, body parsing, the error envelope |
| `validation.py` | Problem Statement 7 and 8.4 |
| `session.py` | per-night state: ordering, the ledger, the decision pipeline |
| `facts.py` | every event field, built-in fact and feature of Rule Language 2 |
| `ruleengine.py` | the compiled-rule evaluator and the operators |
| `compiler.py` | the Gemini rule compiler, its two caches and its retries |
| `prompt.py` | the keyword table, the conventions and the worked example |
| `eventspec.py`, `errors.py`, `timeutil.py` | event types, error codes, Dhaka time |
| `nightrunner.py` | replays a night file and grades every field of every answer |
| `tests/` | three hand-built nights and the derivation of their answers |

## How it works

**Ordering.** Each session has a `next_seq`. An event whose seq is ahead waits
on the session's pulse. Each missing seq gets `config.gap_timeout_ms` of its
own; when that passes the seq is given up and the night moves on. A hard cap of
6 s keeps the whole answer inside 8 s however many seqs are missing. A seq
another request is already holding is never given up. A late copy of a given-up
seq, or of a seq the night has moved past, is `409 STALE_SEQ`.

**Idempotency.** A duplicate gets the stored response for that seq, byte for
byte, even if the rules have changed since. A different payload under a seq we
already hold is `409 PAYLOAD_MISMATCH`.

**The pipeline** (Problem Statement 10.2) runs in order: money in, frozen
account, funds, the rule engine, hold capacity for that Dhaka-clock hour,
freeze, then apply and store. A non-money event skips all of it and gets the
plain ACK.

**The rule engine.** Rules run by priority ascending, ties by id in ascending
code-point order, and a matching `stop` rule ends the pass. Where several rules
match, the worst outcome wins (DECLINE over HOLD over APPROVE) and
`reason_codes` lists each matched rule's reason in evaluation order. Every
condition is exactly true or false: a leaf whose fact is missing, null or of a
type the operator does not accept is false, and a surrounding `not` turns that
into true.

**Facts.** The response carries every built-in fact and feature that an
**enabled** rule of the live ruleset reads, in the order the rules read them,
`null` where the value is missing — including the facts of rules that never ran
because an earlier rule stopped the pass. Event fields are never echoed, and
names the keyword table does not define are left out. The feature table is one
data structure: event types, the key shared with the current event, the
inclusive window `[t−W, t]`, whether the current event counts, the filter, and
whether an empty window gives 0 or nothing at all.

**The compiler.** `SESSION_START` and `RULES_UPDATE` translate their whole
ruleset in a single call whose prompt carries the target language, the
operator table, the full keyword table, the conventions of Rule Language 1.7 and
the worked example from 1.7. Compilation starts the moment the request arrives
rather than when the event takes its turn, so waiting for earlier seqs never
eats into the budget. The output is validated; a ruleset that cannot be
translated is `422 COMPILATION_FAILED`, which takes its seq's turn — after a
failed `SESSION_START` the night runs on the ruleset's default, and after a
failed `RULES_UPDATE` the previous ruleset stays in force.

**Two caches** sit in front of the API. One holds whole rulesets, by the text of
all their rules. The other holds single rules, by their own text: a rule's text
never mentions its own id, so the same sentence always means the same condition
and outcome, and the desk repeating a rule on a later night — or saying it again
under a new id, or using it in a ruleset that only adds one new rule — costs
nothing. A ruleset only sends the model the texts it has never seen, a text
repeated inside one ruleset is sent once, and several nights starting on the
same ruleset at the same moment share one call.

**Retries.** A failure moves straight to the **next model** rather than retrying
the same one: a 429 is almost always a tokens-per-minute bucket, and the next
model has a bucket of its own, so moving on is both faster and likelier to work
than waiting. Once a whole pass of the chain has failed it is tried again after
0.25 s, then 0.5 s, up to three passes. Every attempt is checked against a
6-second total compile budget (`COMPILE_BUDGET_S`) and each request's own
timeout is whatever is left of it, so a provider outage costs the night one
`422` rather than the 8-second limit.

Both Night 0 rulesets compile to exactly the JSON printed in Rule Language 1.7,
in about 2 seconds each.

## Two things worth knowing

**The providers and their limits.** Groq is primary: `openai/gpt-oss-120b`,
then `qwen/qwen3.8-27b`, then `openai/gpt-oss-20b`. Gemini follows —
`gemini-2.5-flash` (the model the original brief named), `gemini-3.6-flash`,
`gemini-3-flash-preview`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`. A
provider with no key is skipped entirely; `GROQ_MODEL` and `GEMINI_MODEL` pin a
first choice within each.

The chain is long because every free tier is capped, and the caps bite in
different ways:

- **Groq** allows 1000 requests a day but only **8000 tokens a minute**, and
  the prompt is about 5000 tokens, so roughly one compile a minute per model.
  Each model has its own bucket, which is why a 429 moves to the next model
  instead of waiting.
- **Gemini** allows only **20 requests a day, per model** — exhausted in a
  single afternoon of testing, which is what pushed Groq to the front.
- `gemini-2.5-flash` is refused outright by this key: *"no longer available to
  new users."* It stays first in the Gemini part of the chain in case the
  grader's key can use it, and is marked unavailable after one 404.
- A model that will not turn its reasoning down (`thinkingConfig` on Gemini,
  `reasoning_effort` on Groq) is retried without that setting and then drops to
  the back of its chain: thinking costs more than the 8 seconds a request has.
  A model named explicitly in `GROQ_MODEL` or `GEMINI_MODEL` is never demoted.

A warm-up on startup translates one throwaway rule, so the first
`SESSION_START` does not spend its 8 seconds discovering a dead model, a
missing one, or a reasoning setting that is refused.

**Puku is not wired in.** Its only documented surface is a *self-hosted*
OpenAI-compatible proxy over `puku-agent-sdk`, which expects a local server, and
no official hosted base URL or model name could be confirmed. Rather than post
the key to a guessed hostname, it is left out.

**`received_at` and duplicates.** It is left out of the payload comparison that
decides `PAYLOAD_MISMATCH`. Nothing in the rules or the pipeline reads it, so a
re-delivery that carries a fresh one is still the same event, and treating it as
a mismatch would turn ordinary duplicates into 409s.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `GROQ_API_KEY` | — | the primary compiler; without any key no ruleset compiles |
| `GROQ_MODEL` | the chain above | pin Groq's first choice |
| `GROQ_API_BASE` | `https://api.groq.com/openai/v1` | Groq's OpenAI-compatible base |
| `GROQ_REASONING_EFFORT` | `low` | how much gpt-oss reasons before answering |
| `GEMINI_API_KEY` | — | the fallback provider |
| `GEMINI_MODEL` | the chain above | pin Gemini's first choice |
| `COMPILE_BUDGET_S` | `6.0` | total wall clock a translation may take, retries included |
| `REQUEST_BUDGET_S` | `7.2` | the budget a request works to, inside the 8 s limit |
| `GEMINI_THINKING_BUDGET` | `0` | thinking tokens for the compiler |
| `LOG_LEVEL` | `INFO` | log level |

## AI tools used

- **Claude Code** (Claude Opus 5) wrote the service: it read both specification
  PDFs and Night 0, designed the ordering and ledger, transcribed the keyword
  table into `facts.py`, wrote the compiler prompt and the tests.
- **Claude** for working through the ambiguous parts of the specification — what
  happens when several rules match, which facts belong in the response, how the
  gap timeout interacts with the 8-second limit.
- **Groq** (`openai/gpt-oss-120b`) inside the service itself, as the rule
  compiler: it is what turns the risk desk's English into the compiled rules the
  engine runs. The **Gemini API** sits behind it as a fallback.

All customers, accounts, events and texts in this round are synthetic, and Byte
City Bank is fictional.
