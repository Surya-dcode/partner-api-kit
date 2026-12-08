import copy
import json
from pathlib import Path

import pytest

from partner_api_kit import compat
from partner_api_kit.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "openapi" / "v1.json").read_text())
WO = ("components", "schemas", "WorkOrderV1")
REQ = ("components", "schemas", "StatusUpdateRequestV1")
POST = ("paths", "/v1/work_orders/{work_order_id}/status_updates", "post")
LIST = ("paths", "/v1/work_orders", "get")


def node(spec, path):
    for part in path:
        spec = spec[part]
    return spec


def changed(mutate):
    new = copy.deepcopy(SPEC)
    mutate(new)
    return compat.diff(SPEC, new)


def codes(changes, severity=None):
    return {c.code for c in changes if severity is None or c.severity == severity}


def test_identical_specs_have_no_changes():
    assert compat.diff(SPEC, copy.deepcopy(SPEC)) == []


# Breaking ------------------------------------------------------------------------------


def test_removed_response_field_is_breaking_everywhere_it_appears():
    changes = changed(lambda s: node(s, WO)["properties"].pop("summary"))
    removed = [c for c in changes if c.code == "response_property_removed"]
    assert all(c.severity == "breaking" for c in removed)
    wheres = {c.where for c in removed}
    assert "GET /v1/work_orders response 200: data[].summary" in wheres
    assert "GET /v1/work_orders/{work_order_id} response 200: summary" in wheres


def test_renamed_field_is_a_removal_plus_an_addition():
    def rename(s):
        props = node(s, WO)["properties"]
        props["technician"] = props.pop("technician_id")
        node(s, WO)["required"] = [
            "technician" if r == "technician_id" else r for r in node(s, WO)["required"]
        ]

    changes = changed(rename)
    assert {"response_property_removed", "response_property_added"} <= codes(changes)
    assert compat.breaking(changes)


def test_response_type_change_is_breaking():
    def retype(s):
        node(s, WO)["properties"]["estimated_duration_minutes"] = {
            "anyOf": [{"type": "string"}, {"type": "null"}]
        }

    assert "response_type_changed" in codes(changed(retype), "breaking")


def test_response_field_becoming_nullable_is_breaking():
    def nullable(s):
        node(s, WO)["properties"]["summary"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}

    assert "response_became_nullable" in codes(changed(nullable), "breaking")


def test_response_field_becoming_optional_is_breaking():
    changes = changed(lambda s: node(s, WO)["required"].remove("status"))
    assert "response_property_became_optional" in codes(changes, "breaking")


def test_format_change_is_breaking():
    def date_only(s):
        node(s, WO)["properties"]["created_at"]["format"] = "date"

    assert "response_format_changed" in codes(changed(date_only), "breaking")


def test_new_required_request_field_is_breaking():
    def add(s):
        node(s, REQ)["properties"]["technician_id"] = {"type": "string"}
        node(s, REQ)["required"].append("technician_id")

    assert "request_property_added_required" in codes(changed(add), "breaking")


def test_optional_request_field_becoming_required_is_breaking():
    changes = changed(lambda s: node(s, REQ)["required"].append("note"))
    assert "request_property_became_required" in codes(changes, "breaking")


def test_request_enum_value_removed_is_breaking():
    def drop(s):
        node(s, REQ)["properties"]["status"]["enum"].remove("cancelled")

    assert "request_enum_value_removed" in codes(changed(drop), "breaking")


def test_request_field_removed_from_a_closed_schema_is_breaking():
    assert node(SPEC, REQ)["additionalProperties"] is False
    changes = changed(lambda s: node(s, REQ)["properties"].pop("note"))
    assert "request_property_removed" in codes(changes, "breaking")


def test_new_required_query_parameter_is_breaking():
    def add(s):
        node(s, LIST)["parameters"].append(
            {"name": "region", "in": "query", "required": True, "schema": {"type": "string"}}
        )

    assert "request_parameter_added_required" in codes(changed(add), "breaking")


def test_request_type_narrowed_is_breaking():
    def narrow(s):
        node(s, REQ)["properties"]["note"] = {"type": "string"}  # "note": null now rejected

    changes = changed(narrow)
    assert "request_null_no_longer_accepted" in codes(changes, "breaking")


def test_removed_operation_and_success_status_are_breaking():
    gone = changed(lambda s: s["paths"].pop("/v1/sites/{site_id}"))
    assert codes(gone, "breaking") == {"operation_removed"}

    def to_200(s):
        responses = node(s, POST)["responses"]
        responses["200"] = responses.pop("201")

    assert "response_status_removed" in codes(changed(to_200), "breaking")


# Allowed -------------------------------------------------------------------------------


def test_additive_changes_pass():
    def additive(s):
        node(s, WO)["properties"]["access_notes"] = {"type": "string"}
        node(s, REQ)["properties"]["photo_count"] = {"type": "integer"}
        node(s, LIST)["parameters"].append(
            {"name": "site_id", "in": "query", "required": False, "schema": {"type": "string"}}
        )
        s["paths"]["/v1/technicians/{id}"] = {"get": {"responses": {"200": {}}}}
        node(s, REQ)["properties"]["status"]["enum"].append("on_hold")

    changes = changed(additive)
    assert compat.breaking(changes) == []
    assert codes(changes, "safe") >= {
        "response_property_added",
        "request_property_added",
        "request_parameter_added",
        "operation_added",
    }


def test_new_response_enum_value_is_a_warning_not_a_failure():
    def add_status(s):
        s["components"]["schemas"]["WorkOrderStatus"]["enum"].append("on_hold")

    changes = changed(add_status)
    assert codes(changes) == {"response_enum_value_added"}
    assert compat.breaking(changes) == []


def test_widening_a_request_type_is_allowed():
    def widen(s):
        node(s, REQ)["properties"]["note"] = {"type": ["string", "null", "integer"]}

    assert compat.breaking(changed(widen)) == []


# The real history and the command line --------------------------------------------------


@pytest.mark.parametrize("release", sorted((ROOT / "openapi" / "releases").glob("*.json")))
def test_current_spec_does_not_break_any_release(release):
    old = json.loads(release.read_text())
    assert compat.breaking(compat.diff(old, SPEC)) == []


def test_cli_exit_codes(tmp_path, capsys):
    new = copy.deepcopy(SPEC)
    node(new, WO)["properties"].pop("summary")
    old_path, new_path = tmp_path / "old.json", tmp_path / "new.json"
    old_path.write_text(json.dumps(SPEC))
    new_path.write_text(json.dumps(new))
    assert cli_main(["diff", str(old_path), str(old_path)]) == 0
    assert cli_main(["diff", str(old_path), str(new_path)]) == 1
    assert "response_property_removed" in capsys.readouterr().out
