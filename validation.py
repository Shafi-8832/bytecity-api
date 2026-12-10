"""Request validation, Problem Statement 7 and 8.4.

Each invalid test event has exactly one problem, so the order checks run in
only has to be sensible: the envelope first, then the session, then the fields
of the type, then the accounts.
"""

from errors import (
    invalid_field,
    missing_field,
    unknown_account,
    unknown_type,
)
from eventspec import (
    AGE_BANDS,
    ENTRY_MODES,
    EVENT_TYPES,
    MONEY,
    RAILS,
    SEGMENTS,
    VERDICTS,
)
from timeutil import parse_date, parse_ts


def is_int(value):
    """JSON integer.  Booleans are not numbers anywhere in this contest."""
    return isinstance(value, int) and not isinstance(value, bool)


def _require(obj, key):
    """Fetch a required key: absent or null is MISSING_FIELD."""
    if not isinstance(obj, dict) or key not in obj or obj[key] is None:
        raise missing_field()
    return obj[key]


def _require_str(obj, key):
    value = _require(obj, key)
    if not isinstance(value, str):
        raise invalid_field()
    return value


def _require_int(obj, key):
    value = _require(obj, key)
    if not is_int(value):
        raise invalid_field()
    return value


def _require_bool(obj, key):
    value = _require(obj, key)
    if not isinstance(value, bool):
        raise invalid_field()
    return value


def _require_enum(obj, key, allowed):
    value = _require_str(obj, key)
    if value not in allowed:
        raise invalid_field()
    return value


def _require_ts(obj, key):
    value = _require(obj, key)
    if parse_ts(value) is None:
        raise invalid_field()
    return value


def _require_amount(obj):
    """Positive whole Taka."""
    value = _require(obj, "amount")
    if not is_int(value):
        raise invalid_field()
    if value <= 0:
        raise invalid_field()
    return value


def _require_object(obj, key):
    value = _require(obj, key)
    if not isinstance(value, dict):
        raise invalid_field()
    return value


def validate_envelope(event):
    """Check the fields every event has.  Returns the event type."""
    if not isinstance(event, dict):
        raise invalid_field()

    _require_str(event, "session_id")

    seq = _require_int(event, "seq")
    if seq < 1:
        raise invalid_field()

    if "type" not in event or event["type"] is None:
        raise missing_field()
    event_type = event["type"]
    if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
        raise unknown_type()

    _require_ts(event, "ts")
    _require_ts(event, "received_at")
    return event_type


def _validate_customer(event):
    customer = _require_object(event, "customer")
    _require_str(customer, "id")
    _require_enum(customer, "segment", SEGMENTS)
    _require_enum(customer, "age_band", AGE_BANDS)
    account_age = _require_int(customer, "account_age_days")
    last_active = _require_int(customer, "last_active_days")
    monthly_out = _require_int(customer, "avg_monthly_out")
    if account_age < 0 or last_active < 0 or monthly_out < 0:
        raise invalid_field()
    _require_str(customer, "home_geo")


def _validate_counterparty(event):
    block = _require_object(event, "counterparty")
    _require_str(block, "account_id")
    _require_str(block, "bank")
    _require_str(block, "name")
    # The key itself is required, but null is a legitimate value.
    if "first_seen" not in block:
        raise missing_field()
    first_seen = block["first_seen"]
    if first_seen is not None and parse_date(first_seen) is None:
        raise invalid_field()


def _validate_merchant(event):
    block = _require_object(event, "merchant")
    _require_str(block, "id")
    _require_str(block, "category")
    _require_str(block, "country")


def _validate_beneficiary(event):
    block = _require_object(event, "beneficiary")
    _require_str(block, "account_id")
    _require_str(block, "bank")
    _require_str(block, "name")


def _validate_memo(event):
    """memo may be absent or null; anything present must be a string."""
    if event.get("memo") is not None and not isinstance(event["memo"], str):
        raise invalid_field()


def _validate_ruleset(ruleset):
    if not isinstance(ruleset, dict):
        raise invalid_field()
    _require_str(ruleset, "version")
    default = _require_object(ruleset, "default")
    _require_str(default, "decision")
    _require_str(default, "reason")
    rules = _require(ruleset, "rules")
    if not isinstance(rules, list):
        raise invalid_field()
    for rule in rules:
        if not isinstance(rule, dict):
            raise invalid_field()
        _require_str(rule, "id")
        _require_int(rule, "priority")
        _require_bool(rule, "enabled")
        _require_str(rule, "text")


def _validate_config(event):
    config = _require_object(event, "config")
    _require_ts(config, "night_start")
    _require_ts(config, "night_end")
    capacity = _require_int(config, "hold_capacity_per_hour")
    gap = _require_int(config, "gap_timeout_ms")
    if capacity < 0 or gap < 0:
        raise invalid_field()
    accounts = _require(config, "accounts")
    if not isinstance(accounts, list):
        raise invalid_field()
    for account in accounts:
        if not isinstance(account, dict):
            raise invalid_field()
        _require_str(account, "account_id")
        _require_str(account, "customer_id")
        _require_int(account, "balance")
    _validate_ruleset(_require(config, "rules"))


def validate_fields(event, event_type):
    """Check the fields of the event's own type (Problem Statement 7.3)."""
    if event_type == "SESSION_START":
        _validate_config(event)
        return
    if event_type == "SESSION_END":
        return
    if event_type == "RULES_UPDATE":
        _validate_ruleset(_require(event, "rules"))
        return
    if event_type == "ANALYST_VERDICT":
        _require_int(event, "ref_seq")
        _require_enum(event, "verdict", VERDICTS)
        return

    # Everything else carries a customer block.
    _validate_customer(event)

    if event_type == "SIM_SWAP":
        return
    if event_type == "LOGIN":
        _require_str(event, "device_id")
        _require_str(event, "geo")
        _require_bool(event, "success")
        return
    if event_type == "DEVICE_CHANGE":
        _require_str(event, "old_device_id")
        _require_str(event, "new_device_id")
        return
    if event_type == "PASSWORD_RESET":
        _require_str(event, "device_id")
        _require_str(event, "method")
        return
    if event_type == "BENEFICIARY_ADD":
        _validate_beneficiary(event)
        return

    # The money events.
    _require_str(event, "account_id")
    _require_amount(event)

    if event_type == "TRANSFER":
        _require_enum(event, "rail", RAILS)
        _require_str(event, "device_id")
        _require_str(event, "geo")
        _validate_counterparty(event)
        _validate_memo(event)
    elif event_type == "MFS_CASHOUT":
        _require_str(event, "agent_id")
        _require_str(event, "geo")
        _validate_memo(event)
    elif event_type == "CARD_TXN":
        _require_str(event, "card_id")
        _validate_merchant(event)
        _require_enum(event, "entry_mode", ENTRY_MODES)
    elif event_type == "BILL_PAY":
        _require_str(event, "biller_category")
    elif event_type == "SALARY_CREDIT":
        _require_str(event, "source")
    elif event_type == "REMITTANCE_IN":
        _require_str(event, "source_country")


def validate_accounts(event, event_type, known_accounts):
    """UNKNOWN_ACCOUNT: the money event's own account, and INTERNAL payees."""
    if event_type not in MONEY:
        return
    if event["account_id"] not in known_accounts:
        raise unknown_account()
    if event_type == "TRANSFER" and event.get("rail") == "INTERNAL":
        if event["counterparty"]["account_id"] not in known_accounts:
            raise unknown_account()
