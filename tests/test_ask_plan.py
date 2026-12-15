"""Planner contracts use no inference server and no production databases."""
from contextlib import closing
import sqlite3

import pytest

import common
from ask_benchmark import CASES
from queries import _ask_plan as catalog
from queries._ask_plan import plan_question


def _unexpected(*args):
    pytest.fail("Recognized requests and explicit limitations must not need a model.")


@pytest.mark.parametrize(("topic", "prompt"), CASES)
def test_benchmark_questions_route_even_if_ollama_is_down(topic, prompt):
    if topic == "clarify":
        with pytest.raises(ValueError):
            plan_question(prompt, infer=_unexpected)
    else:
        assert plan_question(prompt, infer=_unexpected)["topic"] == topic


@pytest.mark.parametrize(("prompt", "expected"), [
    ("What share of revenue came from government grants for 27-2581852 in 2020–2024, "
     "and did it report lobbying?", dict(topic="financials", start=2020, end=2024, lobbying="")),
    ("Show grants received by 59-2885199 in 2023 still pending payee review",
     dict(topic="received", pending_only=True, start=2023, end=2023, eins=["592885199"])),
    ("Show grants made by 23-7315673 from 2020 to 2024", dict(topic="paid", pending_only=False)),
    ("Which disregarded entities were on 23-7315673's 2024 Schedule R?",
     dict(topic="related", disregarded_only=True, start=2024)),
    ("Show audit findings with questioned costs for 04-2103580 in 2023",
     dict(topic="audits", eins=["042103580"], questioned_costs=True, audit_detail="findings")),
    ("List federal audit reports for 042103580", dict(topic="audits", audit_detail="reports")),
    ("Which federal awards did 042103580 have?", dict(topic="audits", audit_detail="awards")),
    ("Did 042103580 appear on the IRS automatic revocation list?", dict(topic="screening")),
    ("Find Jane Example on Schedule L for 012345678",
     dict(topic="people", people_detail="schedule_l", person="Jane Example")),
    ('Find person "Jane Example" on Schedule J in Oregon',
     dict(topic="people", people_detail="schedule_j", person="Jane Example", state="OR")),
    ("Show the top five highest paid officers for 012345678", dict(topic="executives", limit=5, executive_role="officer")),
    ("Who shares a director with 27-2581852?", dict(topic="network", network_detail="people", executive_role="director")),
    ("Who shares an address with 272581852?", dict(topic="network", network_detail="addresses")),
    ("Check high priority risk indicators for 27-2581852 in 2024.", dict(topic="risk", risk_detail="high")),
    ("OLMS vendors for 13-5447695 in 2023", dict(topic="union", union_detail="vendors")),
    ("Which Oregon nonprofits reported lobbying in 2024?", dict(topic="ranking", lobbying="yes", sort="ein")),
    ("Top Oregon nonprofits with government grants >=$2,000,000 and >70% of revenue in 2024",
     dict(topic="ranking", state="OR", min_grants=2000000, grants_strict=False, min_share=70, share_strict=True)),
    ("Show the 10 organizations in Oregon with the highest share of revenue from government grants "
     "and no lobbying activity in 2024", dict(topic="ranking", state="OR", limit=10, lobbying="no", sort="share")),
    ("Show the website for 012345678.", dict(topic="profile")),
])
def test_specific_filters_survive_parsing(prompt, expected):
    result = plan_question(prompt, infer=_unexpected)
    assert expected.items() <= result.items()


def test_conversation_uses_only_returned_subjects_and_switches_sources():
    result = plan_question("Top 10 Oregon nonprofits receiving more than $5 million in government grants in 2024")
    assert (result["state"], result["limit"], result["min_grants"], result["grants_strict"]) == (
        "OR", 10, 5000000, True)
    with pytest.raises(ValueError, match="no matching"):
        plan_question("Which of them reported no lobbying?", {**result, "cohort": []})
    scope = ["042103580", "272581852"]
    narrow = plan_question("Narrow that to at least 75% of revenue from government grants.",
                           {**result, "cohort": scope})
    assert narrow["eins"] == scope
    assert (narrow["min_grants"], narrow["min_share"], narrow["share_strict"]) == (5000000, 75, False)
    assert result["min_share"] is None
    no_activity = plan_question("Which ones reported no lobbying?", {**narrow, "cohort": scope[:1]})
    assert no_activity["lobbying"] == "no" and no_activity["eins"] == scope[:1]
    figures = plan_question("Show their 2023 revenue", {**no_activity, "cohort": scope[:1]})
    assert figures["topic"] == "financials" and figures["eins"] == scope[:1]
    assert figures["min_share"] is None and figures["start"] == 2023
    audited = plan_question("Check those organizations for federal audit findings.", {**no_activity, "cohort": scope[:1]})
    assert audited["topic"] == "audits" and audited["eins"] == scope[:1]
    assert audited["state"] == "" and audited["min_grants"] is None and not audited["lobbying"]
    officers = plan_question("Show me their highest-paid executives.", audited)
    assert (officers["topic"], officers["start"], officers["eins"]) == ("executives", 2024, scope[:1])
    amended = plan_question("Compare their original and amended filings for 2023", officers)
    assert (amended["topic"], amended["start"], amended["end"]) == ("versions", 2023, 2023)
    assert plan_question("What about 2022?", amended)["end"] == 2022
    fresh = plan_question("Who funds 237315673?", amended)
    assert fresh["topic"] == "received" and fresh["start"] is None and fresh["eins"] == ["237315673"]


@pytest.mark.parametrize("question", [
    "Which grants from Oregon?",
    "Show me grants for 27-2581852",
    "Which nonprofits had more than $10 million revenue in 2024?",
    "Which nonprofits reported no lobbying and government grants with more than $2 million in revenue in 2024?",
    "Show state grants received by 27-2581852.",
    "Did 27-2581852 file federal lobbying registrations?",
    "Show revenue for 27-2581852 and all grants received in 2024.",
    "Show federal audit findings and government grants for 272581852 in 2024",
    "Show federal audits for 272581852 in 2021 and 2024.",
    "Show the top 501 Oregon nonprofits receiving government grants in 2023",
    "Show Oregon nonprofits receiving less than $500,000 from government grants in 2024",
    "List risk indicators for 272581852 and 042103580",
    "Show submissions for EIN 12-123456",
    "Show revenue for 042103580 before 2023",
    "Was 042103580 revoked in 2024?",
    "Show all grants received by 042103580 except pending ones",
    "Give me pending grants for all organizations",
])
def test_unsupported_scope_never_falls_back_to_free_sql(question):
    with pytest.raises(ValueError):
        plan_question(question, infer=_unexpected)


@pytest.mark.parametrize("raw", [
    "SELECT * FROM returns", "null", "{}", '["audits"]', '{"topic":"sql"}',
    '{"topic":"unknown"}', '{"topic":"paid","eins":["999999999"]}', '{"topic":[]}',
])
def test_model_can_only_offer_one_known_topic(raw):
    with pytest.raises(ValueError):
        catalog.infer_topic("question", lambda system, prompt: raw)


def test_inferred_intent_preserves_local_subject_and_dates():
    def infer(system, user):
        assert "financials" in system and "012345678" in user
        return '{"topic":"financials"}'
    result = plan_question("How big was 012345678 in 2021?", infer=infer)
    assert result["topic"] == "financials" and result["eins"] == ["012345678"] and result["end"] == 2021


def test_missing_data_is_isolated_by_topic(monkeypatch, tmp_path):
    path = tmp_path / "small.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE returns (filing_id TEXT, ein TEXT)")
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    checks = catalog.capability_status(["sql", "financials", "received"])
    assert not checks["sql"] and checks["financials"] and checks["received"]
    with pytest.raises(ValueError, match="unavailable"):
        catalog.require_available("financials")


def test_ambiguous_short_names_require_explicit_ein(monkeypatch):
    class Candidates:
        def __init__(self, *args):
            pass

        def candidates(self, *args):
            return [("012345678", "Able", "OR"), ("999999999", "Able Services", "NY")]
    monkeypatch.setattr(common, "connect_ro", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(catalog, "FilingSearch", Candidates)
    with pytest.raises(ValueError, match="012345678.*999999999"):
        plan_question('Show financials for "Able" in 2024')
    assert plan_question('Show financials for "Able Services" in 2024')["eins"] == ["999999999"]
