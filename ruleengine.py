"""The compiled-rule evaluator, Rule Language 1.3 and 1.4.

Every condition is exactly true or false.  Nothing ever raises: a leaf whose
fact is missing, null or of a type the operator does not accept is false, and a
surrounding ``not`` turns that false into true.
"""

import unicodedata

from eventspec import SEVERITY
from facts import ALL_KEYWORDS, MISSING, resolve


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def strict_eq(fact, value):
    """JSON equality with strict types: a bool is never a number."""
    if isinstance(fact, bool) != isinstance(value, bool):
        return False
    if isinstance(fact, bool):
        return fact is value
    if _is_number(fact) and _is_number(value):
        return fact == value
    if isinstance(fact, str) and isinstance(value, str):
        return fact == value
    return False


def _fold(text):
    """Unicode NFC normalization and lower-casing, for contains_any."""
    return unicodedata.normalize("NFC", text).lower()


def apply_operator(op, fact, value):
    if op == "is_missing":
        return fact is MISSING

    if fact is MISSING:
        return False

    if op == "eq":
        return strict_eq(fact, value)
    if op == "neq":
        # False as well when the types do not match, by design.
        if isinstance(fact, bool) != isinstance(value, bool):
            return False
        if isinstance(fact, bool):
            return fact is not value
        if _is_number(fact) and _is_number(value):
            return fact != value
        if isinstance(fact, str) and isinstance(value, str):
            return fact != value
        return False

    if op in ("gt", "gte", "lt", "lte"):
        if not _is_number(fact) or not _is_number(value):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value

    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        found = any(strict_eq(fact, element) for element in value)
        return found if op == "in" else not found

    if op == "contains_any":
        if not isinstance(value, list) or not isinstance(fact, str):
            return False
        haystack = _fold(fact)
        for element in value:
            if isinstance(element, str) and _fold(element) in haystack:
                return True
        return False

    # An operator the language does not define never matches.
    return False


class FactReader:
    """Resolves and remembers every fact read for one event."""

    def __init__(self, event, moment, context):
        self.event = event
        self.moment = moment
        self.context = context
        self._cache = {}

    def get(self, name):
        if name in self._cache:
            return self._cache[name]
        value = resolve(name, self.event, self.moment, self.context)
        self._cache[name] = value
        return value


def evaluate_condition(condition, reader):
    if not isinstance(condition, dict):
        return False
    if "all" in condition:
        children = condition["all"]
        if not isinstance(children, list):
            return False
        return all(evaluate_condition(child, reader) for child in children)
    if "any" in condition:
        children = condition["any"]
        if not isinstance(children, list):
            return False
        return any(evaluate_condition(child, reader) for child in children)
    if "not" in condition:
        return not evaluate_condition(condition["not"], reader)
    if "fact" in condition:
        name = condition.get("fact")
        if not isinstance(name, str):
            return False
        return apply_operator(
            condition.get("op"), reader.get(name), condition.get("value")
        )
    return False


def collect_facts(condition, out):
    """Collect leaf fact names in document order, first occurrence wins."""
    if not isinstance(condition, dict):
        return
    for group in ("all", "any"):
        if group in condition and isinstance(condition[group], list):
            for child in condition[group]:
                collect_facts(child, out)
            return
    if "not" in condition:
        collect_facts(condition["not"], out)
        return
    name = condition.get("fact")
    if isinstance(name, str) and name not in out:
        out.append(name)


def evaluation_order(rules):
    """Priority ascending, ties broken by id in ascending code-point order."""
    return sorted(rules, key=lambda rule: (rule.get("priority", 0), rule.get("id", "")))


def reported_fact_names(ruleset):
    """Every fact and feature an enabled rule of the live ruleset reads.

    Event fields are not echoed, and names the keyword table does not define
    are not graded, so they are left out.
    """
    names = []
    for rule in evaluation_order(ruleset.enabled_rules()):
        collect_facts(rule.get("when"), names)
    return [
        name
        for name in names
        if name in ALL_KEYWORDS and not name.startswith("event.")
    ]


def run_rules(ruleset, reader):
    """Evaluate the live ruleset.

    Returns (decision, reason_codes, matched_ids, matched_rules).
    """
    matched = []
    for rule in evaluation_order(ruleset.enabled_rules()):
        if not evaluate_condition(rule.get("when"), reader):
            continue
        matched.append(rule)
        if rule.get("stop") is True:
            break

    if not matched:
        return ruleset.default_decision, [ruleset.default_reason], [], []

    decision = max(
        (rule["then"]["decision"] for rule in matched),
        key=lambda value: SEVERITY.get(value, 0),
    )

    reasons = []
    for rule in matched:
        reason = rule["then"].get("reason", "NONE")
        if reason not in reasons:
            reasons.append(reason)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons = [reason for reason in reasons if reason != "NONE"]
    if not reasons:
        reasons = ["NONE"]

    return decision, reasons, [rule["id"] for rule in matched], matched


def wants_freeze(matched_rules, decision):
    """Step 6: a final DECLINE with any matched DECLINE rule asking to freeze."""
    if decision != "DECLINE":
        return False
    for rule in matched_rules:
        then = rule.get("then", {})
        if then.get("decision") == "DECLINE" and then.get("freeze") is True:
            return True
    return False
