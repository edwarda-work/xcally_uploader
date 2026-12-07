"""Scorecard engine, following the QA lead's sheets.

- Each metric has a weight (each scorecard adds up to 100) and may belong to a
  domain; the Collections scorecard has 5 domains weighted 60/10/10/10/10.
- Each metric is graded 5, 3 or 1, or N/A when it does not apply to the call.
- Each domain is scored on its own metrics that apply (N/A removed from both
  points earned and points possible), then the total is the domain percents
  weighted by domain: 60% x domain 1 + 10% x domain 2 ... A domain keeps its
  full weight when some of its metrics are N/A; a domain that is entirely N/A
  is left out and the others are rescaled. A metric with no domain counts as
  a domain of its own, which gives the plain points-over-possible score.
- Critical fail makes the total 0% (the raw score is kept). It happens when:
  the evaluator marks a critical fail; an auto_fail metric is graded 1; or a
  critical check (kind "check", answered "yes" / "no") is answered "yes".
- Overall fails counts the graded metrics that scored below 5, ignoring N/A.
- The QA tier (Expert / Advanced / QA Clinic) follows from the total.

The full scorecard and grades stay local. xCALLY will receive only an integer
`rating` and a `commentNote` summary on the VoiceRecording.
"""

from __future__ import annotations

GRADES = {"5": 5, "3": 3, "1": 1}
NOT_APPLICABLE = "na"
CHECK_ANSWERS = {"yes", "no"}

# Built-in starting points, copied from the QA lead's sheet (weights in %).
COLLECTIONS_DOMAINS = {
    "Active Repayment Pursuit": [
        ("payment_facilitation", "Payment Facilitation", 10),
        ("commitment_quality", "Commitment Quality", 15),
        ("amount_due_date", "Amount and Due Date Stated", 10),
        ("objection_challenge", "Objection Challenge", 5),
        ("ptp_attempt_quality", "PTP Attempt Quality", 15),
        ("ladder_utilization", "Ladder Utilization", 5),
    ],
    "Contextual Intelligence": [
        ("profile_history", "Profile/History Awareness", 4),
        ("dpd_alignment", "DPD Alignment", 2),
        ("live_signal_parsing", "Live Signal Parsing (acting on information on the call)", 4),
    ],
    "Compliance & Privacy": [
        ("identity_verification", "Identity Verification", 3),
        ("third_party_protection", "Third-Party Data Protection", 3, True),
        ("consequence_language", "Approved Consequence Language", 2),
        ("complaint_handling", "Complaint Handling", 2),
    ],
    "Call Continuity": [
        ("accurate_documentation", "Accurate Documentation", 4, True),
        ("outcome_recording", "Outcome Recording", 4),
        ("follow_up_clarity", "Follow-Up Clarity", 2),
    ],
    "Customer Communication": [
        ("clarity", "Clarity", 2),
        ("confidence_control", "Confidence and Control", 2),
        ("empathy", "Empathy", 2),
        ("active_listening", "Active Listening", 2),
        ("professionalism", "Professionalism", 2),
    ],
}

# Yes/No questions on the Collections form; "yes" sets the call to 0%.
# Together with the two auto_fail metrics above (graded 1 = "No") this is the
# QA manager's full Collections critical-fail list.
COLLECTIONS_CHECKS = [
    ("wrong_documentation", "Wrong Documentation"),
    ("invalid_ptp_logging", "Invalid PTP Logging"),
    ("abuse_harassment", "Abuse / Harassment / Unfair Treatment"),
]

# Built-in starting points, copied from the QA lead's sheets (weights in %).
TEMPLATES = {
    "collections": {
        "name": "Collections QA",
        "items": [{"key": key, "label": label, "weight": weight, "domain": domain, "auto_fail": bool(flag)}
                  for domain, metrics in COLLECTIONS_DOMAINS.items() for key, label, weight, *flag in metrics]
                 + [{"key": key, "label": label, "kind": "check"} for key, label in COLLECTIONS_CHECKS],
    },
    "chat": {
        "name": "Chat QA",
        "items": [
            {"key": "accuracy_compliance", "label": "Accuracy & Compliance", "weight": 30, "auto_fail": True},
            {"key": "resolution_ownership", "label": "Resolution & Ownership", "weight": 25, "auto_fail": True},
            {"key": "personalisation_tone", "label": "Personalisation & Tone", "weight": 20, "auto_fail": True},
            {"key": "communication", "label": "Communication Quality", "weight": 15},
            {"key": "writing", "label": "Writing Quality", "weight": 10},
        ],
    },
}


def validate_items(items: list[dict]) -> list[dict]:
    """Normalise scorecard items.

    A metric ("kind": "metric", the default) has a unique key, a label, a
    positive weight, an auto_fail flag and an optional domain. A critical check
    ("kind": "check") has only a key and a label: it carries no points and is
    answered yes/no. Older scorecards used "critical" for auto_fail.
    """
    if not items:
        raise ValueError("A scorecard needs at least one item.")
    seen: set[str] = set()
    clean = []
    for item in items:
        key = str(item.get("key", "")).strip()
        label = str(item.get("label", "")).strip()
        kind = item.get("kind") or "metric"
        if not key or not label:
            raise ValueError("Every scorecard item needs a key and a label.")
        if key in seen:
            raise ValueError(f"Duplicate scorecard item key: {key}")
        if kind not in {"metric", "check"}:
            raise ValueError(f"Item {key} has an unknown kind: {kind}")
        seen.add(key)
        if kind == "check":
            clean.append({"key": key, "label": label, "kind": "check"})
            continue
        weight = item.get("weight", 1)
        if not isinstance(weight, (int, float)) or isinstance(weight, bool) or weight <= 0:
            raise ValueError(f"Item {key} must have a positive weight.")
        auto_fail = bool(item.get("auto_fail", item.get("critical", False)))
        domain = str(item.get("domain") or "").strip() or None
        clean.append({"key": key, "label": label, "weight": weight, "auto_fail": auto_fail,
                      "domain": domain, "kind": "metric"})
    if not any(item["kind"] == "metric" for item in clean):
        raise ValueError("A scorecard needs at least one graded metric.")
    return clean


def is_check(item: dict) -> bool:
    return item.get("kind") == "check"


def grade_points(grade: int, weight: float) -> float:
    """Points a metric earns for its grade, out of its weight.

    From the sheet: 5 = full weight, 3 = half weight, 1 = "1", read as a
    fifth of the weight (1 out of 5).
    """
    if grade == 5:
        return weight
    if grade == 3:
        return weight / 2
    if grade == 1:
        return weight / 5
    raise ValueError(f"Unknown grade: {grade}")


def score(items: list[dict], answers: dict[str, str], critical_fail: bool = False) -> dict:
    """Score one evaluation.

    answers maps every metric key to "5", "3", "1" or "na" and every check key
    to "yes" or "no". Returns: percent (0 when critically failed, None when
    every metric is N/A), raw_percent (the score before any critical fail),
    critical_failed, auto_failed (keys of auto_fail metrics graded 1 and checks
    answered yes), overall_fails, domains (name, weight, percent per domain, in
    scorecard order; empty without domains) and tier.
    """
    missing = [item["key"] for item in items if item["key"] not in answers]
    if missing:
        raise ValueError(f"Unanswered items: {', '.join(missing)}")
    unknown = set(answers) - {item["key"] for item in items}
    if unknown:
        raise ValueError(f"Answers for items not on this scorecard: {', '.join(sorted(unknown))}")
    invalid = [item["key"] for item in items
               if answers[item["key"]] not in (CHECK_ANSWERS if is_check(item) else {*GRADES, NOT_APPLICABLE})]
    if invalid:
        raise ValueError(f"Grades must be 5, 3, 1 or na (yes or no for critical checks): {', '.join(invalid)}")

    metrics = [item for item in items if not is_check(item)]
    graded = [(item, GRADES[answers[item["key"]]]) for item in metrics if answers[item["key"]] != NOT_APPLICABLE]
    groups = [group for group in _groups(metrics, answers) if group["possible"]]
    weight = sum(group["weight"] for group in groups)
    earned = sum(group["weight"] * group["earned"] / group["possible"] for group in groups)
    raw_percent = round(earned / weight * 100, 1) if weight else None
    auto_failed = ([item["key"] for item, grade in graded if item["auto_fail"] and grade == 1]
                   + [item["key"] for item in items if is_check(item) and answers[item["key"]] == "yes"])
    critical_failed = bool(critical_fail) or bool(auto_failed)
    percent = 0.0 if critical_failed and raw_percent is not None else raw_percent
    return {
        "percent": percent,
        "raw_percent": raw_percent,
        "critical_failed": critical_failed,
        "auto_failed": auto_failed,
        "overall_fails": sum(1 for _, grade in graded if grade < 5),
        "domains": domain_scores(metrics, answers),
        "tier": qa_tier(percent, critical_failed),
    }


def _groups(metrics: list[dict], answers: dict[str, str]) -> list[dict]:
    """Metrics grouped by domain in scorecard order; a metric without a domain is its own group."""
    order: dict[str, dict] = {}
    for item in metrics:
        name = item.get("domain")
        group = order.setdefault(f"d:{name}" if name else f"m:{item['key']}",
                                 {"name": name, "weight": 0, "earned": 0.0, "possible": 0})
        group["weight"] += item["weight"]
        if answers[item["key"]] != NOT_APPLICABLE:
            group["possible"] += item["weight"]
            group["earned"] += grade_points(GRADES[answers[item["key"]]], item["weight"])
    return list(order.values())


def domain_scores(items: list[dict], answers: dict[str, str]) -> list[dict]:
    """Percent per domain over its graded metrics; None when all are N/A."""
    return [{"name": g["name"], "weight": g["weight"],
             "percent": round(g["earned"] / g["possible"] * 100, 1) if g["possible"] else None}
            for g in _groups([i for i in items if not is_check(i)], answers) if g["name"]]


TIERS = ("Expert", "Advanced", "QA Clinic")


def qa_tier(percent: float | None, critical_failed: bool) -> str | None:
    """QA tier for one score, from the PRD: Expert (>= 95%), Advanced
    (90%-94.9%), QA Clinic (< 90% or any critical fail). None when the score
    is N/A (every metric not applicable).
    """
    if percent is None:
        return None
    if critical_failed:
        return TIERS[2]
    if percent >= 95:
        return TIERS[0]
    if percent >= 90:
        return TIERS[1]
    return TIERS[2]


def to_xcally_rating(percent: float | None, critical_failed: bool) -> int | None:
    """Convert a local evaluation result to the integer stored in VoiceRecording.rating."""
    # TODO: decide the xCALLY rating scale with the QA lead before sync is built.
    raise NotImplementedError


def comment_note(scorecard_name: str, percent: float | None, critical_failed: bool, comment: str) -> str:
    """Short human-readable summary written to VoiceRecording.commentNote."""
    result = "N/A" if percent is None else f"{percent:g}%"
    parts = [f"QA {scorecard_name}: {result}"]
    if critical_failed:
        parts.append("CRITICAL FAIL")
    if comment.strip():
        parts.append(comment.strip())
    return " | ".join(parts)
