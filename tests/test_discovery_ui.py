"""Researcher access, filter persistence and evidence drilldown through Flask."""
import csv
from io import StringIO
import re

import pytest

import app
from access.probe import isolated_application
from queries import _discovery as data
from queries import investigative_discovery as ui
from research_access import RESEARCH


KEY = "investigative_discovery"
PATH = "/query/" + KEY
MOUNT = {"environ_overrides": {"SCRIPT_NAME": "/irs990"}}
INFO = {"error": "", "years": [2024, 2023], "built": "2025-04-15", "filings": 1234,
        "skipped": 3, "fac_as_of": "2025-04-12"}


@pytest.fixture(scope="module")
def client():
    with isolated_application(app.create_app) as site:
        yield site.test_client()


def rule_fields(page):
    return dict(re.findall(r'<input type="checkbox" name="rule_(\w+)"([^>]*)>', page))


def test_researcher_access_sources_and_defaults(client, monkeypatch):
    monkeypatch.setattr(data, "availability", lambda: INFO)
    home = client.get("/", **MOUNT).text
    assert "/irs990" + PATH in home and "icons.svg#" + KEY in home
    assert set(RESEARCH[KEY].split()) == {"state", "min_year", "max_year", "match", "discovery_snapshot"} | {
        "rule_" + name for name in data.RULES
    }
    page = client.get(PATH, **MOUNT).text
    assert "/irs990/static/discovery.js" in page and "/irs990/static/discovery.css" in page
    assert "1,234 indexed filings" in page and "3 additional filings" in page
    assert INFO["built"] in page and INFO["fac_as_of"] in page
    assert 'name="_limit" value="100"' in page and "Export CSV" not in page
    fields = rule_fields(page)
    assert set(fields) == set(data.RULES)
    assert {key for key, field in fields.items() if "checked" in field} == set(data.DEFAULTS)
    assert not any("disabled" in field for field in fields.values())
    assert client.post(PATH, data={"rule_unknown": "1"}).status_code == 403


def test_partial_or_missing_coverage(monkeypatch):
    monkeypatch.setattr(data, "availability", lambda: dict(INFO, fac_as_of=""))
    fields = ui.render_fields({"rule_fac_repeat": "1"})
    assert "Federal audit data is unavailable" in fields
    rules = rule_fields(fields)
    assert {key for key, field in rules.items() if "disabled" in field} == {
        key for key in data.RULES if key.startswith("fac_")
    }
    assert not any("checked" in field for field in rules.values())
    monkeypatch.setattr(data, "availability", lambda: {"error": "Index <unavailable>"})
    fields = ui.render_fields({})
    assert "Index &lt;unavailable&gt;" in fields
    assert '<fieldset class="discovery-form" disabled>' in fields


def test_preview_and_full_csv_use_applied_filters(client, monkeypatch):
    link = "https://projects.propublica.org/nonprofits/organizations/001234567/202412345/full"
    row = ("001234567", "Org <script>", "OR", 2023, "990", 2,
           "Diversion reported\nLoan in default", "Line 5 <yes>\nParty A & B",
           "202412345", link, "1")
    other = ("111222333", "Second", *row[2:])
    filters = {"qkey": KEY, "state": "OR", "min_year": "2023", "match": "all",
               "rule_diversion": "1", "rule_loan_default": "1"}
    preview = dict(filters, _limit="1")
    monkeypatch.setattr(data, "availability", lambda: INFO)
    monkeypatch.setattr(data, "search", lambda form: ([row], 2, "snapshot") if form == preview else ([], 0, ""))
    monkeypatch.setattr(data, "prepare_export", lambda form: None)
    monkeypatch.setattr(data, "export_rows", lambda form: iter([row, other]))
    page = client.post(PATH, data=preview, **MOUNT).text
    assert "2 matching filings" in page and "Showing 1." in page and "Second" not in page
    assert 'value="OR" selected' in page and 'value="2023" selected' in page and 'value="all" selected' in page
    assert {k for k, field in rule_fields(page).items() if "checked" in field} == {"diversion", "loan_default"}
    assert "Org &lt;script&gt;" in page and "Org <script>" not in page
    assert "Line 5 &lt;yes&gt;" in page and "Party A &amp; B" in page
    assert page.count('class="discovery-reason"') == 2 and f'href="{link}"' in page
    forms = dict(re.findall(r'<form action="/irs990([^"]+)" method="post">(.*?)</form>', page, re.S))
    dashboard = forms["/query/fraud_risk_dashboard"]
    assert 'name="csrf_token"' in dashboard and 'name="ein" value="001234567"' in dashboard
    assert 'name="external_mode" value="local"' in dashboard
    export = dict(re.findall(r'name="(\w+)" value="([^"]*)"', forms["/export"]))
    assert export.pop("csrf_token") == client.csrf and export == dict(filters, discovery_snapshot="snapshot")
    response = client.post("/export", data=export, **MOUNT)
    assert response.mimetype == "text/csv"
    assert list(csv.reader(StringIO(response.text))) == [data.HEADERS, list(map(str, row)), list(map(str, other))]
    unsafe = (*row[:-2], "javascript:alert(1)", "1")
    monkeypatch.setattr(data, "search", lambda form: ([unsafe], 1, "snapshot"))
    assert "javascript:" not in ui.render_results({}, *ui.run(preview))


def test_errors_and_empty_selection_do_not_reapply_defaults(client, monkeypatch):
    def invalid(form):
        raise ValueError("Choose <one> criterion.")

    monkeypatch.setattr(data, "availability", lambda: INFO)
    monkeypatch.setattr(data, "search", invalid)
    monkeypatch.setattr(data, "prepare_export", invalid)
    page = client.post(PATH).text
    assert "Choose &lt;one&gt; criterion." in page and "Export all" not in page
    assert not any("checked" in field for field in rule_fields(page).values())
    assert client.post("/export", data={"qkey": KEY}).status_code == 409
    monkeypatch.setattr(data, "search", lambda form: ([], 0, ""))
    empty = client.post(PATH, data={"rule_excess": "1"}).text
    assert "No matching filings" in empty and "Export all" not in empty
