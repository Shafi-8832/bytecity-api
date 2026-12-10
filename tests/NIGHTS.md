# The hand-built nights

Three nights in the format of `Night_Watch_Night_0.json`, written against the
specification. Every expected answer was derived by hand from the Problem
Statement and the Rule Language; this file is the derivation, so a failure can
be argued about rather than guessed at.

```bash
python test_nights.py              # one after another, over HTTP
python test_nights.py --parallel    # all three at once, to prove isolation
python test_nights.py --offline     # in-process, no service and no API key
```

Each night also carries, under `compiled`, what every one of its rule texts must
compile to. `--offline` hands those rules to the engine directly, which
separates the two questions: whether the engine and these expected answers
agree, and whether the AI turns the English into those rules. The default run
over HTTP tests both at once.

Two fields are added that the grader's own files do not need: `raw_body`, a
string sent as the request body instead of `event` (the only way to test a body
that is not valid JSON), and `delay_ms`, so the late copy of a dropped event
really does arrive after its slot was given up. A seq that is simply absent from
the deliveries is an event that was lost.

---

## P-A1 — how the desk speaks, and the feature families

`tests/night_a_rules.json`. Two accounts: **A-201** (C-201, BUSINESS, home
Dhaka, avg 100000, opening 500000) and **A-202** (C-202, SALARIED, home Khulna,
avg 25000, opening 60000). `hold_capacity_per_hour` 5.

**Ruleset RA-1**, in force from `SESSION_START`:

| id | priority | what the text says | compiles to |
| --- | --- | --- | --- |
| `R-A-NOT` | 10 | a `not` said once over a two-element `any`, one leaf a list of one | `{"not":{"any":[geo_is_home eq true, segment in ["BUSINESS"]]}}` → DECLINE ACCOUNT_TAKEOVER, stop |
| `R-A-SCAM` | 20 | outcome first, `contains_any` over Bangla and upper case | `{"all":[memo contains_any ["JORUDORI","আপদ"], amount gte 20000]}` → HOLD SOCIAL_ENGINEERING_SCAM, stop |
| `R-A-TYPE` | 30 | "equals the number 1" against a boolean fact | `{counterparty.is_new eq 1}` → DECLINE CARD_TESTING, continue |

`R-A-TYPE` can never match: a boolean is not a number (Rule Language 1.4). The
facts RA-1 reports are `txn.geo_is_home` then `counterparty.is_new` — the rules'
other leaves are `event.*`, which is never echoed.

**Ruleset RA-2**, from the `RULES_UPDATE` at seq 7:

| id | priority | what the text says | compiles to |
| --- | --- | --- | --- |
| `R-A-VEL` | 10 | three things together: a count, a max and a minutes-since | `{"all":[out_count_15m gte 2, tr_max_60m gte 100000, mins_since_out lte 5]}` → DECLINE MULE_ACTIVITY, freeze, stop |
| `R-A-MISS` | 20 | `neq` and `not_in` on facts the event does not have | `{"all":[merchant.category neq "GROCERY", biller_category not_in ["ELECTRICITY"]]}` → HOLD DORMANT_REACTIVATION, continue |
| `R-A-AGENT` | 30 | an `any` over a distinct-count and a last-value | `{"any":[agents_90m gte 2, last_out_memo contains_any ["cash out"]]}` → HOLD MULE_ACTIVITY, continue |
| `R-A-OFF` | 1 | would decline everything — but `enabled` is false | skipped completely, and its facts are not reported |

`R-A-MISS` never matches any event of this night: on a transfer or cash-out both
facts are missing, and a missing fact makes `neq` and `not_in` **false** (Rule
Language 1.4). RA-2 reports `f.out_count_15m`, `f.tr_max_60m`,
`f.mins_since_out`, `f.agents_90m`, `f.last_out_memo`.

### Event by event

| seq | ts | event | why |
| --- | --- | --- | --- |
| 3 | 22:10 | A-201 transfer 120000, Dhaka, new payee X-301, memo "supplier payment" | geo is home, so the `any` is true and the `not` is false. No memo match. `is_new` is true but compared with `1`. **Default APPROVE**, 500000 − 120000 = **380000**. facts `{geo_is_home: true, is_new: true}` |
| 4 | 22:12 | A-202 transfer 30000, Khulna, memo "bhai JORUDORI taka lagbe" | folded, "jorudori" is a substring, and 30000 ≥ 20000 → **HOLD** `R-A-SCAM`. It takes one of the five slots of the 22:00 Dhaka hour. Reserves 30000, so available is 60000 − 30000 = **30000**. facts `{geo_is_home: true, is_new: true}` |
| 5 | 22:13 | A-201 transfer 5000, **Chattogram**, payee first paid 2026-10-05 | away from home, but BUSINESS satisfies the second leaf of the `any`, so the `not` is still false. **Default APPROVE**, 380000 − 5000 = **375000**. facts `{geo_is_home: false, is_new: false}` |
| 6 | 22:14 | A-202 card payment 5000, ELECTRONICS | a card payment carries no `geo`, so `txn.geo_is_home` is missing and that leaf is false; SALARIED is not BUSINESS; the `any` is false and the `not` turns it **true** → **DECLINE** `R-A-NOT`. No freeze was asked for, so `actions` is `[]` and nothing moves: available stays **30000**. facts `{geo_is_home: null, is_new: null}` |
| 7 | 22:20 | `RULES_UPDATE` RA-2 | ACK |
| — | — | **a second delivery of seq 3**, after the update | seq 3 is already stored, so the answer is byte for byte the one above, with RA-1's facts, not RA-2's |
| 8 | 22:22 | A-201 cash-out 15000, agent AG-1, memo "cash out for shop" | **arrives after seq 9**. `out_count_15m` over `[22:07, 22:22]` is 2 (seq 3 and seq 5); `tr_max_60m` is 120000; but the last outgoing payment was seq 5, **9** minutes ago, so `R-A-VEL` misses on its third leaf. `agents_90m` is 1 (this event counts, and there is no earlier cash-out); `last_out_memo` is seq 5's "travel", which does not contain "cash out" → `R-A-AGENT` misses. **Default APPROVE**, 375000 − 15000 = **360000** |
| 9 | 22:24 | A-201 cash-out 10000, agent AG-2, no memo | `out_count_15m` over `[22:09, 22:24]` is 3 (seqs 3, 5, 8); `tr_max_60m` 120000; seq 8 was **2** minutes ago → **DECLINE** `R-A-VEL`, which freezes A-201. It stops before `R-A-AGENT`, which *would* have matched (`agents_90m` is 2), but the facts of that rule are still reported: `agents_90m: 2`, `last_out_memo: "cash out for shop"`. A DECLINE moves nothing: **360000** |
| 10 | 22:26 | A-201 transfer 50000 | A-201 is frozen, so the pipeline ends at step 2: **DECLINE ACCOUNT_FROZEN**, `matched_rules` `[]`, no `facts` at all, **360000** |
| 11 | 22:28 | A-202 transfer 2000, Dhaka, new payee | A-202 has no cash-outs, so `agents_90m` is **0**, not missing — the key is `account_id` and the current event has one. `out_count_15m` over `[22:13, 22:28]` is 1 (only the card payment at 22:14; seq 4 at 22:12 is outside). `tr_max_60m` 30000, `mins_since_out` 14, `last_out_memo` seq 4's memo. **Default APPROVE**. A-202 still has 30000 reserved: 58000 − 30000 = **28000** |

---

## P-B2 — the ledger, analyst verdicts, capacity and freezes

`tests/night_b_ledger.json`. **A-301** (100000), **A-302** (20000), **A-303**
(0). `hold_capacity_per_hour` **1**, so the capacity rule is visible.

**Ruleset RB-1**: `R-B-FRAUD` at priority 5 (`counterparty.confirmed_fraud eq
true` → DECLINE MULE_ACTIVITY, freeze, stop) and `R-B-HOLD` at priority 10
(`amount gte 10000` → HOLD MULE_ACTIVITY, stop). The only reported fact is
`counterparty.confirmed_fraud`.

| seq | ts | event | why | A-301 | A-302 | A-303 |
| --- | --- | --- | --- | --- | --- | --- |
| 3 | 22:05 | INTERNAL 25000 → A-302 | **HOLD**, takes the one slot of hour 22 | 100000 − 25000 reserved → **75000** | 20000 | 0 |
| 4 | 22:06 | A-302 bill 1000 | 20000 − 1000 = **19000**, the proof that the *held* INTERNAL transfer credited A-302 with nothing at all. A bill payment has no payee, so the fact is **null** | 75000 | **19000** | 0 |
| 5 | 22:08 | transfer 15000 → X-901 | the rules say HOLD, the hour is full → step 5 makes it **APPROVE** with `["HOLD_CAPACITY_EXCEEDED"]`, `matched_rules` unchanged `["R-B-HOLD"]` | 85000 − 25000 → **60000** | 19000 | 0 |
| 6 | 22:09 | INTERNAL 3000 → A-303 | below the threshold → default APPROVE; an approved INTERNAL transfer credits the receiver **now** | 82000 − 25000 → **57000** | 19000 | **3000** |
| 7 | 22:10 | verdict LEGIT on seq 3 | the hold is open, so it is captured: the reservation becomes a real debit and A-302 is credited, for the first time. Plain ACK, no `balance_after` | **57000** | **44000** | 3000 |
| 8 | 22:12 | salary 5000 into A-302 | 19000 + 25000 + 5000 = **49000**: credited once, and only at the capture | 57000 | **49000** | 3000 |
| 9 | 22:13 | A-303 bill 2900 | 3000 − 2900 = **100**, the proof that seq 6's credit landed | 57000 | 49000 | **100** |
| 10 | 22:14 | verdict FRAUD on seq 3 | already resolved → no money effect. But a FRAUD verdict on a transfer marks its payee **whatever** was decided about it, so **A-302** is a confirmed fraudster now | | | |
| 11 | 22:16 | verdict FRAUD on seq 5 | seq 5 was never a HOLD → no money effect; **X-901** is marked | | | |
| 12 | 22:18 | verdict FRAUD on seq 2, a login | not a money event → nothing at all | | | |
| 13 | 22:20 | verdict LEGIT on seq 50 | a seq the night has not reached and never will → nothing at all | | | |
| 14 | 22:22 | A-302 transfer 1000 → X-901 | X-901 was marked at seq 11 → **DECLINE** `R-B-FRAUD` with `actions [{FREEZE, A-302}]`. DECLINE moves nothing | 57000 | **49000**, frozen | 100 |
| 15 | 22:24 | remittance 7000 into A-302 | money coming in is credited **even into a frozen account** → **56000** | 57000 | **56000** | 100 |
| 16 | 22:26 | A-302 bill 500 | frozen, so step 2 → **DECLINE ACCOUNT_FROZEN**, no rules read, **56000** | | | |
| 17 | 23:05 | transfer 12000 → X-902 | a **new Dhaka hour**, so the analysts have a slot again → **HOLD** | 57000 − 12000 reserved → **45000** | | |
| 18 | 23:10 | cash-out 10000 | hour 23's one slot is gone → **APPROVE HOLD_CAPACITY_EXCEEDED**. A cash-out has no payee → fact **null** | 47000 − 12000 → **35000** | | |
| 19 | 23:12 | verdict FRAUD on seq 17 | the hold is open → **released**: the 12000 goes back, the balance is untouched. X-902 is marked | **47000** | | |
| 20 | 23:14 | transfer 1000 → X-902 | the released money is spendable again, which the 47000 proves, and X-902 is now confirmed → **DECLINE** `R-B-FRAUD`, freezing **A-301** | **47000** | | |

One rule of 10.3 is deliberately **not** claimed here: that a HOLD turned into an
APPROVE at step 5 does not use capacity. It cannot be seen from outside, because
capacity never comes back inside an hour, so a counter that read 2 instead of 1
would make every later answer identical. `test_core.py` asserts the counter
itself instead.

---

## P-C3 — messy delivery and every rejection

`tests/night_c_delivery.json`. One account **A-401** (50000) and an **empty
ruleset**, so every money event takes the default `APPROVE` / `["NONE"]` and
reports `facts: {}` — which leaves the delivery behaviour as the only thing
under test.

| delivery | expected | why |
| --- | --- | --- |
| a `LOGIN` for this night, before its `SESSION_START` | 400 `UNKNOWN_SESSION` | the session has had no `SESSION_START` |
| a `SESSION_END` for a session id that never starts | 400 `UNKNOWN_SESSION` | same |
| seq 1 `SESSION_START` | 200 ACK | |
| `{"session_id": "S-C3", "seq": 2,` | 400 `MALFORMED_JSON` | not valid JSON |
| `"just a string"` | 400 `MALFORMED_JSON` | valid JSON, not an object |
| an empty body | 400 `MALFORMED_JSON` | |
| seq 2, `type` `"WITHDRAWAL"` | 400 `UNKNOWN_TYPE` | |
| seq 2 transfer with no `amount` | 400 `MISSING_FIELD` | |
| seq 2 cash-out with `agent_id: null` | 400 `MISSING_FIELD` | present with the value null |
| seq 2 transfer with `amount: -5` | 400 `INVALID_FIELD` | not positive |
| seq 2 with `ts: "10-12-2026 22:05"` | 400 `INVALID_FIELD` | a malformed timestamp |
| seq 2 cash-out on `A-999` | 400 `UNKNOWN_ACCOUNT` | not in `config.accounts` |
| **seq 2 cash-out 2000, for real** | 200 APPROVE, **48000** | none of the six rejections took seq 2's turn |
| the same delivery again | the same answer | |
| seq 2 cash-out **9999** | 409 `PAYLOAD_MISMATCH` | a seq we hold, with a different payload |
| **seqs 4 then 3**, 50 ms apart | both 200, 47000 then 46500 | the wave is put back in order before anything is applied |
| seq 5 | **never delivered** | |
| seq 6 card payment 1500 | 200 APPROVE, **45000**, after about 1.5 s | it waits `gap_timeout_ms` for seq 5, gives it up, and goes on |
| seq 5 cash-out, 4 s later | 409 `STALE_SEQ` | a late copy of an event the night gave up on |
| seq 7 transfer 1000 | 200 APPROVE, **44000** | |
| a third delivery of seq 3 | seq 3's stored answer | a duplicate still gets its own answer long after the night moved past it |
| seq 8 `SESSION_END` | 200 ACK | |

---

## What is not in a night file

Two of the cases cannot be driven from a night file against the real service,
because nothing in a *valid* request can make the AI compiler fail on demand —
and Rule Language 1.8 says a 422 is never the expected answer anyway. They are
in `test_core.py` instead, where the compiler is stubbed and made to fail for
one sentinel rule text:

- a `RULES_UPDATE` that cannot be compiled is `422 COMPILATION_FAILED`, **a
  duplicate of it gets the same 422**, the previous ruleset stays in force, and
  the next seq is answered at once, which only happens because the 422 **took
  its seq's turn**;
- a `SESSION_START` that cannot be compiled is the same 422, and the night then
  exists with its config and accounts but no rules, so the next money event
  takes the ruleset's `default`.

`test_core.py` also holds the checks that are about pressure rather than a
scripted night: 30 simultaneous withdrawals on one account, and eight nights
running side by side.
