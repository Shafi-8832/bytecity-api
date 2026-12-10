"""Every fact a rule can read: event fields, built-in facts and features.

Rule Language 1.5, 1.6 and the keyword table of section 2.  The feature table
below is a transcription of that section: event types, the key shared with the
current event, the window in minutes, whether the current event counts, the
filter, and the value when nothing counts.
"""

import math
from datetime import timedelta

from eventspec import MONEY_OUT
from timeutil import dhaka, full_minutes_between, parse_date


class _Missing:
    """A fact that is missing.  Distinct from the JSON value ``null``."""

    __slots__ = ()

    def __repr__(self):
        return "MISSING"

    def __bool__(self):
        return False


MISSING = _Missing()


def get_path(obj, path):
    """Read a dotted path.  Absent or null is MISSING; "" is present."""
    current = obj
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return MISSING
        current = current[part]
    return MISSING if current is None else current


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# Event fields the keyword table defines.  Anything else counts as missing.
# --------------------------------------------------------------------------

EVENT_KEYWORDS = frozenset(
    {
        "event.type",
        "event.amount",
        "event.account_id",
        "event.customer.id",
        "event.customer.segment",
        "event.customer.age_band",
        "event.customer.account_age_days",
        "event.customer.last_active_days",
        "event.customer.avg_monthly_out",
        "event.customer.home_geo",
        "event.geo",
        "event.device_id",
        "event.rail",
        "event.memo",
        "event.counterparty.account_id",
        "event.counterparty.bank",
        "event.counterparty.name",
        "event.counterparty.first_seen",
        "event.agent_id",
        "event.card_id",
        "event.merchant.id",
        "event.merchant.category",
        "event.merchant.country",
        "event.entry_mode",
        "event.biller_category",
        "event.source",
        "event.source_country",
        "event.success",
        "event.old_device_id",
        "event.new_device_id",
        "event.method",
        "event.beneficiary.account_id",
        "event.beneficiary.bank",
        "event.beneficiary.name",
        "event.ref_seq",
        "event.verdict",
    }
)

BUILTIN_KEYWORDS = frozenset(
    {
        "account.balance",
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg",
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)


# --------------------------------------------------------------------------
# Feature table
# --------------------------------------------------------------------------

OUT_FOUR = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


def _filter_big(event):
    amount = get_path(event, "amount")
    return _is_number(amount) and amount >= 10000


def _filter_small_card(event):
    amount = get_path(event, "amount")
    return _is_number(amount) and amount <= 100


def _filter_login_failed(event):
    return event.get("success") is False


def _filter_login_ok(event):
    return event.get("success") is True


def _filter_new_payee(event):
    return get_path(event, "counterparty.first_seen") is MISSING


class Feature:
    """One row of the feature part of the keyword table."""

    __slots__ = (
        "kind",
        "types",
        "key",
        "window",
        "include_current",
        "filt",
        "field",
        "empty",
    )

    def __init__(
        self,
        kind,
        types,
        key,
        window=None,
        include_current=False,
        filt=None,
        field=None,
        empty=MISSING,
    ):
        self.kind = kind
        self.types = frozenset(types)
        self.key = key
        self.window = window
        self.include_current = include_current
        self.filt = filt
        self.field = field
        self.empty = empty


def _count(types, key, window, include_current=False, filt=None):
    return Feature("count", types, key, window, include_current, filt, empty=0)


def _sum(types, key, window, include_current=False, filt=None):
    return Feature(
        "sum", types, key, window, include_current, filt, field="amount", empty=0
    )


def _max(types, key, window, include_current=False, filt=None):
    return Feature(
        "max", types, key, window, include_current, filt, field="amount", empty=MISSING
    )


def _nunique(field, types, key, window, include_current=False, filt=None):
    return Feature(
        "nunique", types, key, window, include_current, filt, field=field, empty=0
    )


def _last(field, types, key, filt=None):
    return Feature("last", types, key, None, False, filt, field=field, empty=MISSING)


def _mins_since(types, key, filt=None):
    return Feature("mins_since", types, key, None, False, filt, empty=MISSING)


FEATURES = {
    "f.agents_90m": _nunique(
        "agent_id", {"MFS_CASHOUT"}, "account_id", 90, include_current=True
    ),
    "f.bills_20m": _count({"BILL_PAY"}, "account_id", 20),
    "f.card_30m": _count({"CARD_TXN"}, "card_id", 30),
    "f.card_cnt_5m": _count({"CARD_TXN"}, "card_id", 5),
    "f.card_count_10m": _count({"CARD_TXN"}, "card_id", 10),
    "f.card_max_120m": _max({"CARD_TXN"}, "card_id", 120, include_current=True),
    "f.card_max_30m": _max({"CARD_TXN"}, "card_id", 30),
    "f.card_txn_15m": _count({"CARD_TXN"}, "card_id", 15),
    "f.cash_count_60m": _count({"MFS_CASHOUT"}, "customer.id", 60),
    "f.cash_max_45m": _max({"MFS_CASHOUT"}, "account_id", 45),
    "f.cashouts_10m": _count({"MFS_CASHOUT"}, "account_id", 10),
    "f.cp_senders_30m": _nunique(
        "account_id", {"TRANSFER"}, "counterparty.account_id", 30, include_current=True
    ),
    "f.cust_amt_60m": _sum({"TRANSFER", "LOGIN"}, "customer.id", 60),
    "f.dev_big_60m": _count(
        {"TRANSFER", "MFS_CASHOUT"}, "device_id", 60, filt=_filter_big
    ),
    "f.dev_fail_30m": _count({"LOGIN"}, "device_id", 30, filt=_filter_login_failed),
    "f.dev_people_60m": _nunique(
        "customer.id", {"LOGIN", "TRANSFER"}, "device_id", 60
    ),
    "f.devices_60m": _nunique("device_id", {"LOGIN"}, "customer.id", 60),
    "f.failed_25m": _count({"LOGIN"}, "customer.id", 25, filt=_filter_login_failed),
    "f.last_memo": _last("memo", {"TRANSFER"}, "account_id"),
    "f.last_out_memo": _last("memo", {"TRANSFER", "MFS_CASHOUT"}, "account_id"),
    "f.last_reset_method": _last("method", {"PASSWORD_RESET"}, "customer.id"),
    "f.mins_since_device_change": _mins_since({"DEVICE_CHANGE"}, "customer.id"),
    "f.mins_since_fail": _mins_since(
        {"LOGIN"}, "customer.id", filt=_filter_login_failed
    ),
    "f.mins_since_login": _mins_since({"LOGIN"}, "customer.id", filt=_filter_login_ok),
    "f.mins_since_out": _mins_since(OUT_FOUR, "account_id"),
    "f.mins_since_reset": _mins_since({"PASSWORD_RESET"}, "customer.id"),
    "f.mins_since_sim_swap": _mins_since({"SIM_SWAP"}, "customer.id"),
    "f.new_device": _last("new_device_id", {"DEVICE_CHANGE"}, "customer.id"),
    "f.out_cnt_60m": _count(OUT_FOUR, "account_id", 60),
    "f.out_new_sum_90m": _sum(
        {"TRANSFER"}, "account_id", 90, filt=_filter_new_payee
    ),
    "f.out_sum_30m_inc": _sum(OUT_FOUR, "account_id", 30, include_current=True),
    "f.payers_60m": _nunique(
        "account_id", {"TRANSFER"}, "counterparty.account_id", 60
    ),
    "f.senders_15m": _nunique(
        "account_id", {"TRANSFER"}, "counterparty.account_id", 15, include_current=True
    ),
    "f.senders_to_cp_60m": _nunique(
        "account_id", {"TRANSFER"}, "counterparty.account_id", 60, include_current=True
    ),
    "f.small_card_10m": _count(
        {"CARD_TXN"}, "card_id", 10, filt=_filter_small_card
    ),
    "f.tr_max_60m": _max({"TRANSFER"}, "account_id", 60),
}

# The {N} families.  No other window is defined.
for _n in (20, 30, 45, 60):
    FEATURES["f.failed_logins_%dm" % _n] = _count(
        {"LOGIN"}, "customer.id", _n, filt=_filter_login_failed
    )
for _n in (10, 15, 20, 25, 30):
    FEATURES["f.out_count_%dm" % _n] = _count(OUT_FOUR, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES["f.out_sum_%dm" % _n] = _sum(OUT_FOUR, "account_id", _n)

FEATURE_KEYWORDS = frozenset(FEATURES)
ALL_KEYWORDS = EVENT_KEYWORDS | BUILTIN_KEYWORDS | FEATURE_KEYWORDS


# --------------------------------------------------------------------------
# Computing a feature over the night's history
# --------------------------------------------------------------------------


def _type_tagged(value):
    """Values of different types differ, so tag each value with its type."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    return (type(value).__name__, value)


def compute_feature(name, event, moment, history):
    """Compute feature *name* for *event* (whose ts is *moment*).

    *history* is the list of HistoryEntry for every valid, non-duplicate event
    already processed in this night, in seq order.
    """
    spec = FEATURES.get(name)
    if spec is None:
        return MISSING

    key_value = get_path(event, spec.key)
    if key_value is MISSING:
        # The current event has no value at the feature's key.
        return MISSING

    window_start = None
    if spec.window is not None:
        window_start = moment - _minutes(spec.window)

    candidates = []
    for entry in history:
        past = entry.event
        if entry.type not in spec.types:
            continue
        if _type_tagged(get_path(past, spec.key)) != _type_tagged(key_value):
            continue
        if window_start is not None and not (window_start <= entry.ts <= moment):
            continue
        if spec.filt is not None and not spec.filt(past):
            continue
        candidates.append(entry)

    if spec.kind == "mins_since":
        if not candidates:
            return MISSING
        return full_minutes_between(candidates[-1].ts, moment)

    if spec.kind == "last":
        if not candidates:
            return MISSING
        value = get_path(candidates[-1].event, spec.field)
        return value

    pool = [entry.event for entry in candidates]
    if spec.include_current and (spec.filt is None or spec.filt(event)):
        pool.append(event)

    if spec.kind == "count":
        return len(pool)

    if spec.kind == "sum":
        total = 0
        for item in pool:
            value = get_path(item, spec.field)
            if _is_number(value):
                total += value
        return total

    if spec.kind == "max":
        values = [
            get_path(item, spec.field)
            for item in pool
            if _is_number(get_path(item, spec.field))
        ]
        return max(values) if values else MISSING

    if spec.kind == "nunique":
        seen = set()
        for item in pool:
            value = get_path(item, spec.field)
            if value is MISSING:
                continue
            seen.add(_type_tagged(value))
        return len(seen)

    return MISSING


def _minutes(count):
    return timedelta(minutes=count)


# --------------------------------------------------------------------------
# Built-in facts
# --------------------------------------------------------------------------


def compute_builtin(name, event, moment, context):
    """Built-in facts of Rule Language 1.5.

    *context* carries what only the session knows: the available balance just
    before this event, the confirmed-fraud payees, and the night's history.
    """
    event_type = event.get("type")
    is_money_out = event_type in MONEY_OUT

    if name == "account.balance":
        if not is_money_out:
            return MISSING
        return context["balance"]

    if name == "txn.hour":
        if not is_money_out:
            return MISSING
        return dhaka(moment).hour

    if name == "txn.geo_is_home":
        if not is_money_out:
            return MISSING
        geo = get_path(event, "geo")
        home = get_path(event, "customer.home_geo")
        if geo is MISSING or home is MISSING:
            return MISSING
        return geo == home

    if name == "txn.amount_pct_of_monthly_avg":
        if not is_money_out:
            return MISSING
        amount = get_path(event, "amount")
        average = get_path(event, "customer.avg_monthly_out")
        if not _is_number(amount) or not _is_number(average):
            return MISSING
        return int(math.floor(amount * 100 / max(1, average)))

    if name == "counterparty.is_new":
        if event_type != "TRANSFER":
            return MISSING
        return get_path(event, "counterparty.first_seen") is MISSING

    if name == "counterparty.first_seen_days":
        if event_type != "TRANSFER":
            return MISSING
        raw = get_path(event, "counterparty.first_seen")
        if raw is MISSING:
            return MISSING
        first_seen = parse_date(raw)
        if first_seen is None:
            return MISSING
        return (dhaka(moment).date() - first_seen).days

    if name == "counterparty.confirmed_fraud":
        if event_type != "TRANSFER":
            return MISSING
        payee = get_path(event, "counterparty.account_id")
        if payee is MISSING:
            return MISSING
        return payee in context["confirmed_fraud"]

    if name == "counterparty.mins_since_beneficiary_add":
        if event_type != "TRANSFER":
            return MISSING
        payee = get_path(event, "counterparty.account_id")
        customer = get_path(event, "customer.id")
        if payee is MISSING or customer is MISSING:
            return MISSING
        latest = None
        for entry in context["history"]:
            if entry.type != "BENEFICIARY_ADD":
                continue
            if get_path(entry.event, "customer.id") != customer:
                continue
            if get_path(entry.event, "beneficiary.account_id") != payee:
                continue
            latest = entry
        if latest is None:
            return MISSING
        return full_minutes_between(latest.ts, moment)

    return MISSING


def resolve(name, event, moment, context):
    """Resolve any keyword of the table for this event."""
    if name in EVENT_KEYWORDS:
        return get_path(event, name[len("event.") :])
    if name in BUILTIN_KEYWORDS:
        return compute_builtin(name, event, moment, context)
    if name in FEATURE_KEYWORDS:
        return compute_feature(name, event, moment, context["history"])
    # Anything the keyword table does not define counts as missing.
    return MISSING
