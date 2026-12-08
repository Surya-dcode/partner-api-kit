from pathlib import Path

from partner_api_kit import spec

ROOT = Path(__file__).resolve().parents[1]


def test_checked_in_spec_matches_the_code():
    assert spec.is_current(ROOT / "openapi" / "v1.json"), (
        "openapi/v1.json is stale. Run: partner-api-kit openapi --write, review the diff, "
        "and commit it."
    )


def test_spec_exposes_no_internal_names():
    text = (ROOT / "openapi" / "v1.json").read_text()
    internal_names = ["tech_id", "assigned_technician_id", "assignee", "est_duration_s"]
    internal_names += ["sched_start", '"SCHED"', '"WIP"']
    for internal in internal_names:
        assert internal not in text
