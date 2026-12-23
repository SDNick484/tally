"""The Home Assistant example in docs/home-assistant.yaml, checked against real summaries.

Each value_template and availability template is rendered with Jinja2 against the JSON
that /api/summary returns, for a normal ledger, an empty one, a ledger that is not
configured, and one whose projection is still null. The example uses only built-in Jinja
features, so plain Jinja2 with strict undefined names is enough: a renamed field fails
here, not on the host.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jinja2
import pytest
import yaml

from tally import db
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.summary import summary

REPO = Path(__file__).parent.parent
EXAMPLE = REPO / "docs" / "home-assistant.yaml"
README = REPO / "README.md"
DOC = REPO / "docs" / "home-assistant.md"

START = datetime(2026, 11, 1, tzinfo=UTC)
NOW = datetime(2026, 11, 11, 6, tzinfo=UTC)
KEYS = [
    ApiKey("apikey_test_alpha", "logwatch", "active"),
    ApiKey("apikey_test_beta", "cookbooks", "active"),
]
HOUR = "2026-11-01T00:00:00Z"


class _Loader(yaml.SafeLoader):
    """The example's !secret tag, read as a visible placeholder, so the file parses
    without a secrets.yaml and an inline value would show up in the test."""


_Loader.add_constructor("!secret", lambda loader, node: f"<secret {loader.construct_scalar(node)}>")


@pytest.fixture(scope="module")
def example():
    return yaml.load(EXAMPLE.read_text(), Loader=_Loader)


@pytest.fixture
def resource(example):
    (entry,) = example["rest"]
    return entry


def _sensors(resource):
    return [*resource["sensor"], *resource["binary_sensor"]]


def _cost(key, micro):
    return CostRow(HOUR, key, "claude-haiku-5-5", micro, micro, 1)


def _summary(make_settings, data_dir, rows=(), refreshed=NOW, synced=NOW, admin_key="made-up"):
    """A real summary() over a real ledger in its own folder, round-tripped through JSON
    like the HTTP API."""
    data_dir.mkdir()
    env = {"DATA_DIR": str(data_dir), "CREDIT_USD": "100"}
    if admin_key:
        env["ANTHROPIC_ADMIN_KEY"] = admin_key
    settings = make_settings(**env)
    with db.connect(settings.db_path) as conn:
        db.save_api_keys(conn, KEYS, NOW)
        if rows:
            db.replace_costs(conn, CostSpan(START, NOW, tuple(rows), refreshed))
        if synced:
            db.log_sync(conn, synced, synced, data_refreshed_at=refreshed if rows else None)
        return json.loads(json.dumps(summary(conn, settings, NOW)))


@pytest.fixture
def variants(make_settings, tmp_path):
    return {
        "normal": _summary(
            make_settings,
            tmp_path / "normal",
            rows=[_cost("apikey_test_alpha", 30_000_000), _cost("apikey_test_beta", 10_000_000)],
        ),
        "empty": _summary(make_settings, tmp_path / "empty", synced=None),
        "not configured": _summary(
            make_settings,
            tmp_path / "unconfigured",
            rows=[_cost("apikey_test_alpha", 5_000_000)],
            admin_key="",
        ),
        "null projection": _summary(
            make_settings,
            tmp_path / "null",
            rows=[_cost("apikey_test_alpha", 5_000_000)],
            refreshed=START + timedelta(hours=1),
        ),
    }


def _render(template, data):
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    return env.from_string(template).render(value_json=data).strip()


def _available(entity, data):
    """Home Assistant reads a rendered availability template as a boolean, and so do
    the tests: only the literal text True or False is accepted."""
    if "availability" not in entity:
        return True
    text = _render(entity["availability"], data)
    assert text in ("True", "False"), f"{entity['unique_id']} renders {text!r}"
    return text == "True"


def _numeric(entity):
    return "unit_of_measurement" in entity or "state_class" in entity


def test_resource_and_schedule(resource):
    assert resource["resource"] == "http://tally.example.com:8795/api/summary"
    assert resource["scan_interval"] == 900  # 15 minutes, in seconds
    assert resource["headers"] == {"Authorization": "<secret tally_authorization>"}


def test_the_token_is_never_inline():
    lines = [line for line in EXAMPLE.read_text().splitlines() if not line.lstrip().startswith("#")]
    assert "Authorization: !secret tally_authorization" in "\n".join(lines)
    assert not any("Bearer" in line for line in lines)


def test_sensor_names_are_unique(resource):
    ids = [entity["unique_id"] for entity in _sensors(resource)]
    assert len(ids) == len(set(ids)) == 7


def test_no_monetary_device_class_with_a_measurement(resource):
    """Home Assistant allows device_class monetary only with state_class total."""
    for entity in _sensors(resource):
        if entity.get("device_class") == "monetary":
            assert entity.get("state_class") == "total", entity["unique_id"]


def test_every_field_named_exists_in_a_real_summary(resource, variants):
    """Renaming a field in summary() fails here, before it reaches a host."""
    data = variants["normal"]
    templates = []
    for entity in _sensors(resource):
        templates += [entity["value_template"], entity.get("availability", "")]
    for template in templates:
        for name in re.findall(r"value_json\.([a-z_]+)", template):
            assert name in data, f"{template} names {name}, not in summary()"
    assert {"name", "micro_usd"} <= set(data["by_app"][0])


def test_every_template_renders_in_every_variant(resource, variants):
    for data in variants.values():
        for entity in _sensors(resource):
            # StrictUndefined raises on output, so a missing field fails here.
            _render(entity["value_template"], data)
            _available(entity, data)


def _states(resource, data):
    return {
        entity["unique_id"]: (_available(entity, data), _render(entity["value_template"], data))
        for entity in _sensors(resource)
    }


def test_normal_ledger(resource, variants):
    assert _states(resource, variants["normal"]) == {
        "tally_spent": (True, "40.00"),
        "tally_remaining": (True, "60.00"),
        "tally_percent_used": (True, "40.0"),
        "tally_projected": (True, "117.07"),  # 40.00 over 10.25 days of data, 30-day cycle
        "tally_top_app": (True, "logwatch"),
        "tally_stale": (True, "off"),
        "tally_last_sync_failed": (True, "off"),
    }


def test_empty_ledger_is_unavailable_not_zero(resource, variants):
    states = _states(resource, variants["empty"])
    assert states["tally_spent"] == (True, "0.00")  # configured, and nothing spent yet
    assert states["tally_remaining"] == (True, "100.00")
    assert states["tally_percent_used"] == (True, "0.0")
    assert states["tally_projected"][0] is False
    assert states["tally_top_app"][0] is False
    assert states["tally_last_sync_failed"][0] is False
    assert states["tally_stale"] == (True, "on")


def test_not_configured_makes_spend_unavailable(resource, variants):
    states = _states(resource, variants["not configured"])
    assert states["tally_spent"][0] is False
    assert states["tally_remaining"][0] is False


def test_null_projection_is_unavailable(resource, variants):
    data = variants["null projection"]
    assert data["projected_usd"] is None
    states = _states(resource, data)
    assert states["tally_projected"][0] is False
    assert states["tally_top_app"] == (True, "logwatch")


def test_failed_last_sync_is_on(resource, make_settings, tmp_path):
    settings = make_settings(DATA_DIR=str(tmp_path), ANTHROPIC_ADMIN_KEY="made-up")
    with db.connect(settings.db_path) as conn:
        db.log_sync(conn, NOW, NOW, error="HTTP 500")
        data = json.loads(json.dumps(summary(conn, settings, NOW)))
    states = _states(resource, data)
    assert states["tally_last_sync_failed"] == (True, "on")


def test_a_numeric_sensor_is_a_number_whenever_available(resource, variants):
    for data in variants.values():
        for entity in _sensors(resource):
            if _numeric(entity) and _available(entity, data):
                float(_render(entity["value_template"], data))  # raises if not a number


def test_the_doc_links_the_example_and_the_readme_links_the_doc():
    assert "home-assistant.yaml" in DOC.read_text()
    assert "docs/home-assistant.md" in README.read_text()
    assert "https://www.home-assistant.io/integrations/rest/" in DOC.read_text()
