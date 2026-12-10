"""The prompt that turns the risk desk's English into compiled rules.

It carries everything the translation needs and nothing else: the target
language, the operator table, the full keyword table of Rule Language 2, the
wording conventions of Rule Language 1.7 and the worked example from 1.7.
"""

LANGUAGE = """\
# The target language

A compiled rule is JSON:

  { "id": string,
    "when": condition,
    "then": { "decision": "APPROVE"|"HOLD"|"DECLINE",
              "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"
                        |"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
              "freeze": boolean },
    "stop": boolean }

A condition is one of:

  { "fact": <keyword>, "op": <operator>, "value": <JSON value> }
  { "all": [ condition, ... ] }     every child is true; an empty all is true
  { "any": [ condition, ... ] }     at least one child is true; an empty any is false
  { "not": condition }              the child is false

Nesting is at most 5 levels deep.

# Operators

  eq, neq          equal / not equal.  value has the same JSON type as the fact.
                   Strings compare exactly: case-sensitive, no trimming.
  gt, gte, lt, lte numeric comparison.  value is an integer.
  in, not_in       value is an array; the fact equals one of / none of the elements.
  contains_any     value is an array of strings; after NFC normalization and
                   lower-casing of both sides, the fact contains at least one
                   element as a substring.
  is_missing       the fact is missing or null.  value is ignored; use null.

Every number is a whole number.  Booleans are true/false and are never numbers.
"""

KEYWORD_TABLE = """\
# The keyword table: every fact a rule can use

A rule can only use what this table defines.  Link each phrase of the text to
exactly one row and use that row's keyword.

## Event fields, read from the current event

  event.type                        the event type
  event.amount                      the amount in whole Taka (money events)
  event.account_id                  the customer's own account at the bank
  event.customer.id                 the customer
  event.customer.segment            STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL
  event.customer.age_band           18-25, 26-35, 36-45, 46-59, 60+
  event.customer.account_age_days   days since the account was opened
  event.customer.last_active_days   days since the customer was last active before tonight
  event.customer.avg_monthly_out    average monthly outgoing amount in Taka
  event.customer.home_geo           the customer's usual city or district
  event.geo                         where this event was made (transfer, MFS cash-out, login)
  event.device_id                   the device used (transfer, login, password reset)
  event.rail                        NPSB, BEFTN, RTGS or INTERNAL
  event.memo                        free text the customer wrote on a transfer or MFS cash-out
  event.counterparty.account_id     the payee's account (transfer)
  event.counterparty.bank           the payee's bank (transfer)
  event.counterparty.name           the payee's name (transfer)
  event.counterparty.first_seen     the date this customer first paid this payee, or null
  event.agent_id                    the MFS agent who paid the cash out
  event.card_id                     the card used (card payment)
  event.merchant.id                 the merchant (card payment)
  event.merchant.category           what the merchant sells, e.g. GROCERY
  event.merchant.country            the merchant's country, e.g. BD
  event.entry_mode                  ONLINE or POS
  event.biller_category             what kind of bill, e.g. ELECTRICITY
  event.source                      who paid the salary
  event.source_country              where the remittance came from
  event.success                     whether the login worked
  event.old_device_id               the device before the change
  event.new_device_id               the device after the change
  event.method                      how the password was reset, e.g. SMS_OTP or CALL_CENTER
  event.beneficiary.account_id      the account saved as a payee (beneficiary add)
  event.beneficiary.bank            the saved payee's bank
  event.beneficiary.name            the saved payee's name
  event.ref_seq                     the seq of the earlier event a verdict is about
  event.verdict                     FRAUD or LEGIT

## Built-in facts

  account.balance                   what the customer could still spend from the
                                    account just before this event
  txn.hour                          the hour a clock in Dhaka showed, 0-23
  txn.geo_is_home                   whether the place is exactly the customer's home_geo
  txn.amount_pct_of_monthly_avg     floor(amount x 100 / max(1, avg_monthly_out)):
                                    the amount as a percentage of the monthly average
  counterparty.is_new               whether this is a transfer to a payee this
                                    customer has never paid before
  counterparty.first_seen_days      how many days ago the customer first paid this payee
  counterparty.confirmed_fraud      whether the analysts have confirmed this payee
                                    as a fraudster
  counterparty.mins_since_beneficiary_add
                                    full minutes since this customer last added this
                                    payee as a beneficiary

## Features, computed from the night's history

Each feature's window is "in the N minutes before this event", both ends
included.  A feature either counts the current event or does not, and that is
part of its definition, so wording like "counting this one too", "including
this one" or "this one does not count" belongs to the keyword and is never a
reason to treat the fact as undefined.  Where nothing below says otherwise, the
current event does not count.

  f.agents_90m          number of different MFS agents (event.agent_id) who paid out
                        cash from the same account in the last 90 minutes, counting
                        this event too
  f.bills_20m           number of bill payments of the same account in the last 20 minutes
  f.card_30m            number of card payments of the same card in the last 30 minutes
  f.card_cnt_5m         number of card payments of the same card in the last 5 minutes
  f.card_count_10m      number of card payments of the same card in the last 10 minutes
  f.card_max_120m       largest amount among the card payments of the same card in the
                        last 120 minutes, counting this event too
  f.card_max_30m        largest amount among the card payments of the same card in the
                        last 30 minutes
  f.card_txn_15m        number of card payments of the same card in the last 15 minutes
  f.cash_count_60m      number of MFS cash-outs of the same customer in the last 60 minutes
  f.cash_max_45m        largest amount among the MFS cash-outs of the same account in the
                        last 45 minutes
  f.cashouts_10m        number of MFS cash-outs of the same account in the last 10 minutes
  f.cp_senders_30m      number of different sending accounts among the transfers to the
                        same payee account in the last 30 minutes, counting this
                        event too
  f.cust_amt_60m        sum of the amounts of the transfers or logins of the same customer
                        in the last 60 minutes
  f.dev_big_60m         number of transfers or MFS cash-outs of the same device whose
                        amount is at least 10000, in the last 60 minutes
  f.dev_fail_30m        number of failed logins of the same device in the last 30 minutes
  f.dev_people_60m      number of different customers among the logins or transfers of the
                        same device in the last 60 minutes
  f.devices_60m         number of different devices among the logins of the same customer
                        in the last 60 minutes
  f.failed_25m          number of failed logins of the same customer in the last 25 minutes
  f.failed_logins_20m   number of failed logins of the same customer in the last 20 minutes
  f.failed_logins_30m   number of failed logins of the same customer in the last 30 minutes
  f.failed_logins_45m   number of failed logins of the same customer in the last 45 minutes
  f.failed_logins_60m   number of failed logins of the same customer in the last 60 minutes
  f.last_memo           the free text (memo) on the latest earlier transfer of the
                        same account
  f.last_out_memo       the free text (memo) on the latest earlier transfer or MFS
                        cash-out of the same account
  f.last_reset_method   the method of the latest earlier password reset of the same customer
  f.mins_since_device_change
                        whole minutes since the latest earlier device change of the
                        same customer
  f.mins_since_fail     whole minutes since the latest earlier failed login of the
                        same customer
  f.mins_since_login    whole minutes since the latest earlier successful login of the
                        same customer
  f.mins_since_out      whole minutes since the latest earlier outgoing payment (transfer,
                        MFS cash-out, card payment or bill payment) of the same account
  f.mins_since_reset    whole minutes since the latest earlier password reset of the
                        same customer
  f.mins_since_sim_swap whole minutes since the latest earlier SIM swap of the same customer
  f.new_device          the new device of the latest earlier device change of the
                        same customer
  f.out_cnt_60m         number of outgoing payments (transfer, MFS cash-out, card payment
                        or bill payment) of the same account in the last 60 minutes
  f.out_count_10m       same count, over the last 10 minutes
  f.out_count_15m       same count, over the last 15 minutes
  f.out_count_20m       same count, over the last 20 minutes
  f.out_count_25m       same count, over the last 25 minutes
  f.out_count_30m       same count, over the last 30 minutes
  f.out_new_sum_90m     sum of the amounts of the transfers of the same account to payees
                        never paid before, in the last 90 minutes
  f.out_sum_15m         sum of the amounts of the outgoing payments (transfer, MFS cash-out,
                        card payment or bill payment) of the same account, last 15 minutes
  f.out_sum_30m         the same sum, over the last 30 minutes
  f.out_sum_30m_inc     the same sum over the last 30 minutes, counting this event too
                        (f.out_sum_30m is the one that does not)
  f.out_sum_60m         the same sum, over the last 60 minutes
  f.out_sum_90m         the same sum, over the last 90 minutes
  f.payers_60m          number of different sending accounts among the transfers to the
                        same payee account in the last 60 minutes, not counting this event
  f.senders_15m         number of different sending accounts among the transfers to the
                        same payee account in the last 15 minutes, counting this event too
  f.senders_to_cp_60m   number of different sending accounts among the transfers to the
                        same payee account in the last 60 minutes, counting this event too
  f.small_card_10m      number of card payments of the same card whose amount is at most
                        100, in the last 10 minutes
  f.tr_max_60m          largest amount among the transfers of the same account in the
                        last 60 minutes

There are no other facts and no other windows.  Read every row before deciding
that a phrase has no keyword: the desk always says a fact with enough detail
that exactly one row fits, so a phrase that names what is counted or measured,
over which events, for which account, card, device, customer or payee, and over
a window that is listed above, is that row even when the words differ.  Only
when the table really has nothing (a risk score, a count over a window that is
not listed, a different event type) keep the phrase's own wording as the fact
name: it will then be read as a missing fact.  Never invent a keyword that only
looks like a listed one, and never substitute a different window for the one the
text names.
"""

CONVENTIONS = """\
# How the desk speaks (the conventions every text follows)

Wording is free and changes from rule to rule: the outcome may come first or
last, in one sentence or two.  Only the meaning is fixed.

  Names            Never a code name.  Every fact is named by its meaning, with
                   enough detail that exactly one keyword fits.  "the number of
                   outgoing payments (transfers, MFS cash-outs, card payments or
                   bill payments) from the same account in the 10 minutes before
                   this one" is f.out_count_10m.  Outgoing payments are always
                   said with their four kinds.
  Numbers          In digits, exactly as in the rule: 50000, 60, -5.  "Taka" or
                   "minutes" may follow.
  Open text        Memo words, names, places, merchant and biller categories,
                   reset methods: in double quotes, exactly, with case, spacing
                   and Bangla kept.  Use the quoted text verbatim as the value.
  Published enums  Rails, segments, age bands, entry modes and verdicts may be
                   said in plain words that fit exactly one value: "sent by RTGS"
                   is event.rail eq "RTGS"; "elderly customers" is
                   event.customer.segment eq "ELDERLY"; "aged 60 or more" is
                   event.customer.age_band eq "60+".
  Types            Booleans are true/false; null is null.  When a value's type
                   differs from what the fact holds, the type is named: "the
                   number 1" means the number 1, "the string \\"7000\\"" means the
                   string "7000".  Reproduce that type exactly.
  Boundaries       gte: "X or more", "at least X".  lte: "X or less", "no more
                   than X".  gt: "more than X".  lt: "less than X".  Nothing
                   vague is ever used.
  Not and missing  neq: "is not equal to", "is something other than".  not:
                   "it is not the case that ...", said once over the whole group
                   it covers.  is_missing: "is missing or null".
  Lists            Every element, in order: "is one of" is in, "is none of" is
                   not_in, also for a list of one element.  "is not equal to" is
                   only ever neq.  "contains any of these, ignoring case: ..." is
                   contains_any.  An empty list or group is said as one, with what
                   it gives: "one of an empty list of values, which is never true".
  Grouping         Never a bare "A and B or C".  Nested all/any are said as
                   "both ... and ...", "either ... or ...", "all of these: ...",
                   "any one of these: ...", or a spoken list ("three things: ...").
  Nothing extra    Every part of the condition is said, and nothing else.  No
                   purpose, no extra condition.

The outcome is always said completely, once:

  decision         "approve it" -> APPROVE; "hold it (for the analysts)" -> HOLD;
                   "decline it" -> DECLINE.  Said even when it equals the default.
  reason           "as an account takeover" -> ACCOUNT_TAKEOVER; "as mule
                   activity" -> MULE_ACTIVITY; "as a social engineering scam" ->
                   SOCIAL_ENGINEERING_SCAM; "as card testing" -> CARD_TESTING;
                   "as a dormant reactivation" -> DORMANT_REACTIVATION; "with no
                   fraud reason" -> NONE.
  freeze           "and freeze the account" -> true.  Otherwise false.  Only on
                   DECLINE rules.
  stop             "and don't check any further rules" -> true.  "and keep
                   checking the rest" -> false.  Always said.

A reason code or a memo may hint at what a rule is for.  That is context only:
the text decides.  Translate the text exactly, even where it looks like a
mistake, and never add a check of your own.
"""

EXAMPLE = """\
# Worked example

Input rules:

  [ { "id": "R-ATO-02",
      "text": "Decline it as an account takeover and freeze the account when three
      things come together: the customer's latest SIM swap was 60 minutes ago or
      less, it's a transfer to a payee this customer has never paid before, and
      either the amount is at least 50000 Taka or this account already made at
      least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill
      payment) in the 10 minutes before this one. Once that matches, don't check
      any further rules." },
    { "id": "R-ATO-03",
      "text": "If the customer has failed to log in 2 or more times in the 45
      minutes before this event, and their SIM was swapped 60 minutes ago or less,
      hold it for the analysts as an account takeover, and keep checking the
      rest." } ]

Correct output:

{"rules": [
  { "id": "R-ATO-02",
    "when": { "all": [
      { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 },
      { "fact": "counterparty.is_new", "op": "eq", "value": true },
      { "any": [ { "fact": "event.amount", "op": "gte", "value": 50000 },
                 { "fact": "f.out_count_10m", "op": "gte", "value": 1 } ] } ] },
    "then": { "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true },
    "stop": true },
  { "id": "R-ATO-03",
    "when": { "all": [
      { "fact": "f.failed_logins_45m", "op": "gte", "value": 2 },
      { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 } ] },
    "then": { "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER" },
    "stop": false } ]}

Note that "it's a transfer to a payee this customer has never paid before" is the
single keyword counterparty.is_new, not a test on event.type, and that the two
boundary words ("at least", "or less") pick gte and lte.
"""

INSTRUCTIONS = """\
You are the compiler of Byte City Bank's Night Watch rule language.  You are
given the rules of one ruleset, each as an id and one piece of spoken English.
Translate every rule into the compiled form.

Rules of the job:
  - Output one JSON object: {"rules": [ compiled rule, ... ]}.  No prose, no
    markdown fence.
  - One compiled rule per input rule, in the same order, with the same id.
  - Use only the keywords of the table.  Use only the operators listed.
  - Say the whole condition and nothing more: no check the text does not state.
  - "then" always has decision and reason; include "freeze": true only when the
    text says to freeze the account.  "stop" is always present.
  - A single condition needs no all/any wrapper, but wrapping it in
    {"all": [ ... ]} is also correct.
"""


def build_prompt(rules):
    """Assemble the one-shot prompt for a whole ruleset."""
    import json

    payload = json.dumps(
        [{"id": rule["id"], "text": rule["text"]} for rule in rules],
        ensure_ascii=False,
        indent=2,
    )
    return "\n\n".join(
        [
            INSTRUCTIONS,
            LANGUAGE,
            KEYWORD_TABLE,
            CONVENTIONS,
            EXAMPLE,
            "# Now translate this ruleset\n\nInput rules:\n\n" + payload,
            'Answer with {"rules": [...]} only.',
        ]
    )
