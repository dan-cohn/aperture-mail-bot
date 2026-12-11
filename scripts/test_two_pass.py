#!/usr/bin/env python3
"""
Checks for the enrichment floor (main._apply_enrichment_floor).

    python scripts/test_two_pass.py [triage_log_lines.txt]

Offline rule checks always run. Pass a file of Cloud Run "Triage: cat=" log lines
(timestamp, then text) to also replay every real first-pass/second-pass pair it
contains and report what the floor would have changed.
"""
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import _apply_enrichment_floor
from triage.schemas import ACTION_MAP, TriageResult

failures: list[str] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    print(f"  {'PASS' if passed else 'FAIL'}  {name}{f'  — {detail}' if detail else ''}")
    if not passed:
        failures.append(name)


def result(cat: int, summary: str = "s") -> TriageResult:
    return TriageResult(category=cat, is_urgent=cat <= 2, summary=summary,
                        reasoning="r", suggested_action=ACTION_MAP[cat])


MSG = {"subject": "Action needed: Secure your MileagePlus account"}


def rules() -> None:
    print("\nRules")
    out = _apply_enrichment_floor(result(1, "snippet"), result(11, "full-body detail"), MSG)
    check("alert -> unsubscribe is held at the alert", out.category == 1 and out.action == "ALERT")
    check("held result keeps the full-body summary", out.summary == "full-body detail")
    check("held result is still urgent", out.is_urgent is True)
    check("hold is explained in the record", "Enrichment floor" in out.reasoning)

    out = _apply_enrichment_floor(result(2), result(1, "otp 123456"), MSG)
    check("promotion within the alert tier is allowed (2 -> 1)", out.category == 1 and out.summary == "otp 123456")

    out = _apply_enrichment_floor(result(1), result(2), MSG)
    check("1 -> 2 is held at 1 (both alerts, 1 ranks higher)", out.category == 1)

    same = result(1, "full")
    check("agreeing passes return the second pass as-is",
          _apply_enrichment_floor(result(1), same, MSG) is same)

    for low in (3, 5, 8, 9, 10, 11, 12):
        out = _apply_enrichment_floor(result(2), result(low), MSG)
        if out.category != 2:
            check(f"cat 2 -> cat {low} held", False, f"got {out.category}")
            break
    else:
        check("cat 2 is held against every lower category (3,5,8,9,10,11,12)", True)


def replay(path: str) -> None:
    print(f"\nReplay of logged first/second-pass pairs ({path})")
    rows = []
    for line in open(path):
        m = re.match(r"(\S+)\s.*Triage: cat=(\d+).*subject='(.*)'", line.rstrip())
        if m:
            rows.append((datetime.fromisoformat(m.group(1).replace("Z", "+00:00")), int(m.group(2)), m.group(3)))
    pairs = [(c1, c2, s1) for (t1, c1, s1), (t2, c2, s2) in zip(rows, rows[1:])
             if s1 == s2 and c1 in (1, 2) and (t2 - t1).total_seconds() < 20]
    before = sum(1 for c1, c2, _ in pairs if ACTION_MAP[c2] != "ALERT")
    after = 0
    for c1, c2, s in pairs:
        out = _apply_enrichment_floor(result(c1), result(c2), {"subject": s})
        if out.action != "ALERT":
            after += 1
    print(f"  pairs: {len(pairs)}  | demoted out of ALERT before: {before}  | after: {after}")
    check("no logged alert is demoted out of ALERT by the second pass", after == 0)
    check("replay found the demotions it is meant to stop", before > 0, f"{before} found")


if __name__ == "__main__":
    rules()
    if len(sys.argv) > 1:
        replay(sys.argv[1])
    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)
