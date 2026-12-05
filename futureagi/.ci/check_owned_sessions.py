"""Check the owned-session job's pytest JUnit report, not its collection total."""

import sys
import xml.etree.ElementTree as ET
from collections import Counter

# Counts include parametrized cases. Update deliberately when adding/removing tests.
EXPECTED = {
    "model_hub.tests.test_ch25_annotation_queue_session_validation_sliceE": 5,
    "tracer.tests.test_ch25_session_bulkselect_and_scorecol_sliceF": 11,
    "tracer.tests.test_ch25_session_eval_candidate_and_target_sliceC": 9,
    "tracer.tests.test_ch25_session_trace_ids_sliceD": 13,
    "tracer.tests.test_ch25_trace_session_fields_reader": 68,
}


def check(report):
    counts = Counter()
    seen = set()
    for case in report.iter("testcase"):
        classname, name = case.get("classname", ""), case.get("name", "")
        module = next(
            (m for m in EXPECTED if classname == m or classname.startswith(m + ".")),
            None,
        )
        if not module or not name:
            raise ValueError(f"Unexpected session case: {classname}::{name}")
        if (classname, name) in seen:
            raise ValueError(f"Duplicate session case: {classname}::{name}")
        seen.add((classname, name))
        for outcome in ("skipped", "failure", "error"):
            if case.find(outcome) is not None:
                raise ValueError(
                    f"Session case did not pass ({outcome}): {classname}::{name}"
                )
        counts[module] += 1
    for module, expected in EXPECTED.items():
        if counts[module] != expected:
            raise ValueError(
                f"{module}: expected {expected} passed cases, got {counts[module]}"
            )


if __name__ == "__main__":
    try:
        check(ET.parse(sys.argv[1]).getroot())
    except ValueError as exc:
        sys.exit(str(exc))
