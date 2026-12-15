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
    ("Review all grants received by 59-2885199 in 2023", dict(topic="received", pending_only=False)),
    ("Include only pending grants paid by 59-2885199 in 2023", dict(topic="paid", pending_only=True)),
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


@pytest.mark.parametrize("qualifier", [
    "that need review", "with review holds", "requiring payee review",
    "awaiting review", "under review", "still pending payee review", "on hold",
])
def test_grant_review_filters(qualifier):
    plan = plan_question(f"List grants received by 59-2885199 in 2023 {qualifier}", infer=_unexpected)
    assert (plan["topic"], plan["eins"], plan["pending_only"]) == ("received", ["592885199"], True)


@pytest.mark.parametrize(("direction", "topic"), [
    ("from", "paid"), ("by", "paid"), ("to", "received"),
])
@pytest.mark.parametrize(("question", "year"), [
    ("Which payments {} 01-2345678 still await payee review?", None),
    ("List pending payments {} 01-2345678 in 2023.", 2023),
    ("Show payments {} 01-2345678 in 2023 that need recipient review.", 2023),
    ("List grant payments {} EIN 01-2345678 pending recipient review in 2023", 2023),
    ("Are there disbursements {} 01-2345678 awaiting confirmation?", None),
])
def test_review_status_does_not_determine_direction(direction, topic, question, year):
    result = plan_question(question.format(direction), infer=_unexpected)
    assert (result["topic"], result["pending_only"], result["eins"]) == (topic, True, ["012345678"])
    assert result["start"] == result["end"] == year


@pytest.mark.parametrize(("phrase", "topic"), [
    ("grant payments made by", "paid"), ("grant payments made to", "received"),
    ("grant payments received from", "paid"), ("grant payments received by", "received"),
    ("grants funded by", "paid"), ("grants awarded to", "received"),
    ("grants disbursed by", "paid"), ("grants disbursed to", "received"),
    ("grants paid by", "paid"), ("grants paid to", "received"),
])
@pytest.mark.parametrize(("prefix", "suffix", "pending"), [
    ("pending", "", True), ("all", " including pending ones", False),
])
def test_direction_and_scope_for_passive_phrases(phrase, topic, prefix, suffix, pending):
    question = f"List {prefix} {phrase} 01-2345678 in 2023{suffix}."
    result = plan_question(question, infer=_unexpected)
    assert (result["topic"], result["pending_only"], result["eins"]) == (topic, pending, ["012345678"])
    assert result["start"] == result["end"] == 2023


@pytest.mark.parametrize("topic", ["paid", "received"])
def test_review_followups_preserve_scope_and_can_swap_direction(topic):
    previous = plan_question(f"List grants {topic} by 01-2345678 in 2023.", infer=_unexpected)
    assert previous["topic"] == topic and not previous["pending_only"]
    for text, expected in [
        ("Only those still pending review.", topic),
        ("Now show pending payments to them.", "received"),
        ("Now show pending payments from them.", "paid"),
    ]:
        result = plan_question(text, previous, infer=_unexpected)
        assert result["topic"] == expected and result["pending_only"]
        assert result["eins"] == ["012345678"] and result["start"] == result["end"] == 2023
    with pytest.raises(ValueError, match="Forecast"):
        plan_question("Now forecast their revenue for 2030.", previous, infer=_unexpected)


def test_grant_direction_changes_preserve_review_until_explicit_reset():
    held = plan_question("List pending payments to 01-2345678 and 98-7654321 in 2021-2023", infer=_unexpected)
    paid = plan_question("What about payments from them?", held, infer=_unexpected)
    assert paid["topic"] == "paid" and paid["pending_only"]
    assert (paid["eins"], paid["start"], paid["end"]) == (["012345678", "987654321"], 2021, 2023)
    all_in = plan_question("Now all payments to them", paid, infer=_unexpected)
    assert all_in["topic"] == "received" and not all_in["pending_only"]
    assert not plan_question("Show revenue in 2023", paid, infer=_unexpected)["pending_only"]
    assert plan_question("What about investment income?", paid, infer=_unexpected)["topic"] == "profile"
    for question in ("What income was paid to them?", "What about their payroll?"):
        with pytest.raises(ValueError):
            plan_question(question, paid, infer=_unexpected)


@pytest.mark.parametrize("question", [
    "Forecast revenue for 01-2345678 in 2030.",
    "What revenue is expected for 59-2885199 in 2030?",
    "What revenue will 59-2885199 have in 2030?",
    "What is the projected revenue of 01-2345678 for 2030?",
    "What will the revenue of 01-2345678 be in 2030?",
    "Show future expenses of 01-2345678.",
    "Give me revenue projections for 01-2345678.",
    "Predict government grants for 01-2345678 in 2030.",
    "How much revenue will 01-2345678 report next year?",
    "How much will 01-2345678 spend in the coming fiscal year?",
])
def test_forecasts_cannot_be_reinterpreted_as_reported_amounts(question):
    with pytest.raises(ValueError, match="Forecast"):
        plan_question(question, infer=_unexpected)


@pytest.mark.parametrize(("question", "expected"), [
    ("How much revenue did 01-2345678 report in 2023?", "financials"),
    ("What government grants did 01-2345678 report in 2023?", "financials"),
    ("Show membership dues for 01-2345678 in 2023.", "profile"),
    ("List the contractors paid by 01-2345678 in 2023.", "contractors"),
    ("Show payments to contractors for 01-2345678 in 2023.", "contractors"),
    ("Show investment income for 01-2345678 in 2023.", "profile"),
])
def test_reported_fields_keep_their_own_sources(question, expected):
    result = plan_question(question, infer=_unexpected)
    assert result["topic"] == expected and not result["pending_only"]
    assert result["eins"] == ["012345678"] and result["start"] == result["end"] == 2023


@pytest.mark.parametrize("question", [
    "List pending payments from 01-2345678 to 98-7654321.",
    "Show all pending payments to or from 01-2345678.",
    "Show grants paid to 01-2345678 in 2023 without pending matches.",
    "Show pending payments from and to 01-2345678.",
    "List payments by/to 01-2345678 pending review.",
    "Show pending incoming and outgoing payments for 01-2345678.",
    "Show pending payments for 01-2345678.",
    "Show payments to 01-2345678.",
    "Show pending payroll payments by 01-2345678.",
    "Show loan payments by 01-2345678 under review.",
    "Show pending payments from 01-2345678 and by 98-7654321.",
])
def test_ambiguous_or_unrelated_payments_never_default_to_incoming_grants(question):
    with pytest.raises(ValueError):
        plan_question(question, infer=_unexpected)


def test_explicit_profile_years_allow_newest_first_order_but_not_a_relative_period():
    result = plan_question("What were membership dues for 01-0017496 for 2023 and 2024, most recent first?",
                           infer=_unexpected)
    assert result["topic"] == "profile" and result["eins"] == ["010017496"]
    assert (result["start"], result["end"]) == (2023, 2024)
    with pytest.raises(ValueError, match="exact year"):
        plan_question("List membership dues for 01-0017496, most recent first", infer=_unexpected)
    with pytest.raises(ValueError, match="sort order"):
        plan_question("Show grants paid by 01-0017496 in 2023 and 2024, most recent first", infer=_unexpected)


def test_grant_cohort_and_followup_direction():
    paid = plan_question("Show grants from 27-2581852 and 23-7315673 between 2020 and 2024",
                         infer=_unexpected)
    assert paid["topic"] == "paid" and paid["eins"] == ["272581852", "237315673"]
    assert (paid["start"], paid["end"]) == (2020, 2024)
    held = plan_question("Only those with review holds", paid, infer=_unexpected)
    assert held["topic"] == "paid" and held["pending_only"]
    incoming = plan_question("Now show grants paid to them including pending ones", held, infer=_unexpected)
    assert incoming["topic"] == "received" and not incoming["pending_only"]
    assert incoming["eins"] == paid["eins"]
    direct = plan_question("Show grants received by EIN 27-2581852 OR EIN 23-7315673", infer=_unexpected)
    assert direct["topic"] == "received" and direct["eins"] == paid["eins"]


@pytest.mark.parametrize("question", [
    "Which grants did 27-2581852 give to 23-7315673 in 2024?",
    "Which grants did 27-2581852 receive from 23-7315673 in 2024?",
    "Show grants paid by 27-2581852 to 23-7315673",
    "Show grants received by 23-7315673 from 27-2581852",
    "Show grants paid between 27-2581852 and 23-7315673",
    "Show grants received by 59-2885199 from donors in OR",
    "Show grants paid by 59-2885199 to NY recipients",
    "Show grants received by 59-2885199 with no review holds",
    "List grants received by 59-2885199 that don't need review",
    "Show grants received by 59-2885199 with completed review",
])
def test_unsupported_grant_filters_do_not_expand_results(question):
    with pytest.raises(ValueError):
        plan_question(question, infer=_unexpected)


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


@pytest.mark.parametrize(("question", "topic"), [
    ("Which grants did 27-2581852 give to others?", "paid"),
    ("Show the grants 27-2581852 gave to other organizations", "paid"),
    ("Show grants paid to others by 27-2581852", "paid"),
    ("Who were the grants 27-2581852 paid to?", "paid"),
    ("Who has 27-2581852 paid grants to?", "paid"),
    ("Who did EIN 27-2581852 award grants to?", "paid"),
    ("Who has 27-2581852 distributed grants to?", "paid"),
    ("Which organizations did 27-2581852 make grants to?", "paid"),
    ("Which grants was 27-2581852 awarded?", "received"),
    ("Who awarded grants to 27-2581852?", "received"),
    ("Who received grants from 27-2581852?", "paid"),
    ("Which nonprofits received grants from 27-2581852?", "paid"),
    ("Which nonprofits gave grants to 27-2581852?", "received"),
    ("List the grants 27-2581852 received from others", "received"),
])
def test_grant_questions_identify_the_role_of_the_named_organization(question, topic):
    result = plan_question(question, infer=_unexpected)
    assert result["topic"] == topic and result["eins"] == ["272581852"]


@pytest.mark.parametrize("question", [
    "Show grants 26-1931594 awarded in 2023 awaiting confirmation",
    "Which grants did 26-1931594 award in 2023 pending review?",
    "Who did 26-1931594 pay grants to in 2023 that are still on hold?",
])
def test_active_filer_is_the_donor_even_when_a_match_is_pending(question):
    plan = plan_question(question, infer=_unexpected)
    assert (plan["topic"], plan["eins"], plan["pending_only"]) == ("paid", ["261931594"], True)
    assert plan["start"] == plan["end"] == 2023


@pytest.mark.parametrize("question", [
    "List grants 26-1931594 paid to charities in 2023",
    "Which grants did 26-1931594 award to charities in 2023?",
    "Show pending payments to nonprofits by 26-1931594 in 2023",
    "List all grants received from foundations by 26-1931594",
    "List grants paid to local groups by 26-1931594",
])
def test_other_party_filter_cannot_reverse_the_named_subject(question):
    with pytest.raises(ValueError):
        plan_question(question, infer=_unexpected)
