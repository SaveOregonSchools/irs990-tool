"""Keep the source-level FAC evidence when reducing repetition on screen and in print."""
from copy import deepcopy

import pytest

from queries import _risk_queue as queue
from queries import fraud_risk_dashboard as dashboard


def _report():
    report_id = "2024-09-GSAFAC-0000001234"
    refs = [f"AWARD-{n:05}" for n in (4, 2, 3, 1)]
    awards = [dict(award_reference=ref, federal_agency_prefix="14", federal_award_extension="267",
                   federal_program_name="Test <Program>", additional_award_identification=f"Grant {i}")
              for i, ref in enumerate(refs)]
    findings = [dict(reference_number=code, award_reference=ref, type_requirement=requirement,
                     is_material_weakness=high, is_significant_deficiency=not high, is_questioned_costs=True)
                for code, requirement, high in [("2024-001", "H", True), ("2024-002", "N", False)]
                for ref in refs]
    return dict(report_id=report_id, general=dict(report_id=report_id, audit_year=2024, is_public=True),
                ein_match="primary_ein", findings=findings, federal_awards=awards)


def _observations(*reports):
    return dashboard._external_indicators(dict(fac=dict(status="ok", reports=reports)), [])


def _result(observations):
    score, leads = queue.prepare(observations, [])
    return dict(ein="123456789", org_name="Test", risk_score=score, leads=leads)


def _visible(lead):
    trace = lead["tables"][1]
    return lead.get("display_tables", {}).get(trace["title"], trace)["rows"]


def test_one_row_per_matching_finding_and_program_keeps_all_awards_and_original_evidence():
    report = _report()
    original = deepcopy(report)
    result = _result(_observations(report))
    assert report == original
    lead, = result["leads"]
    assert result["risk_score"] == lead["points"] == 20
    assert len(lead["tables"][1]["rows"]) == 8
    first, second = _visible(lead)
    assert [first["label"], second["label"]] == ["2024-001", "2024-002"]
    assert first["cells"][2] == "Material weakness, Questioned costs"
    assert second["cells"][2] == "Significant deficiency, Questioned costs"
    assert first["cells"][3].startswith("H — ") and second["cells"][3].startswith("N — ")
    assert first["cells"][4] != second["cells"][4]
    awards = "4 awards\nAWARD-00004, AWARD-00002, AWARD-00003, AWARD-00001"
    for printing in (False, True):
        html = queue.render(result, printing)
        assert html.count("2024-001") == html.count("2024-002") == 1
        assert html.count("ALN 14.267 · Test &lt;Program&gt;") == html.count(awards) == 2
        assert "Test <Program>" not in html and report["report_id"] in html
    raw = _observations(report)
    raw[0].pop("display_tables")
    ungrouped = _result(raw)
    assert lead["evidence_version"] == ungrouped["leads"][0]["evidence_version"]
    exported = list(queue.export(result))
    assert exported == list(queue.export(ungrouped))
    evidence = dict(zip(queue.HEADERS, exported[0]))["evidence_by_period"]
    assert evidence.count("2024-001") == evidence.count("2024-002") == 4


@pytest.mark.parametrize("field, value", [
    ("type_requirement", "A"), ("prior_finding_ref_numbers", "2023-009"),
    ("is_other_matters", True), ("is_modified_opinion", False), ("is_questioned_costs", None),
])
def test_distinct_requirements_prior_references_or_flags_are_separate(field, value):
    report = _report()
    report["findings"][1][field] = value
    first, different, second = _visible(_result(_observations(report))["leads"][0])
    assert [first["label"], different["label"], second["label"]] == ["2024-001", "2024-001", "2024-002"]
    assert "3 awards" in first["cells"][1] and "AWARD-00002" not in first["cells"][1]
    assert different["cells"][1] == "AWARD-00002"


def test_grouping_requires_the_same_resolved_program_and_a_numbered_finding():
    report = _report()
    report["federal_awards"][1]["federal_award_extension"] = "268"
    report["federal_awards"][2]["federal_program_name"] = "Different"
    rows = _visible(_result(_observations(report))["leads"][0])
    assert len(rows) == 6
    assert [r["cells"][0] for r in rows[:3]] == [
        "ALN 14.267 · Test <Program>", "ALN 14.268 · Test <Program>", "ALN 14.267 · Different",
    ]
    for kind in ("unnumbered", "missing", "ambiguous", "historic", "incomplete", "mismatch"):
        report = _report()
        if kind == "unnumbered":
            for finding in report["findings"]:
                finding["reference_number"] = "GSA_MIGRATION"
        elif kind == "missing":
            report["federal_awards"] = []
        elif kind == "ambiguous":
            report["federal_awards"] *= 2
        elif kind == "historic":
            report["general"]["source_era"] = "historic"
        else:
            for award in report["federal_awards"]:
                if kind == "incomplete":
                    award["federal_program_name"] = ""
                else:
                    award["report_id"] = "foreign"
        lead, = _result(_observations(report))["leads"]
        assert len(_visible(lead)) == 8, kind


def test_additional_evidence_remains_visible():
    items = _observations(_report())
    items[0]["tables"].append(dict(title="Supplemental evidence", columns=["Source"],
                                   rows=[dict(label="2024", cells=["Additional record"])]))
    html = queue.render(_result(items))
    assert "4 awards" in html and "Additional record" in html


def test_repeat_marks_duplicate_counts_and_separate_reports():
    report = _report()
    for item in report["findings"]:
        item.update(is_repeat_finding=True, prior_finding_ref_numbers="2023-002")
    report["findings"].append(dict(report["findings"][0]))
    result = _result(_observations(report))
    first, second = _visible(result["leads"][0])
    assert "4 awards\nAWARD-00004 (2 records)" in first["cells"][1]
    assert "Prior 2023-002" in first["cells"][2] and first["marks"] == {2: "check"}
    assert 'class="rq-mark-check">Material weakness' in queue.render(result)
    assert "2 records" not in second["cells"][1]
    other = _report()
    merged, = _result(_observations(report, other))["leads"]
    assert len(_visible(merged)) == 17
    other["report_id"] = other["general"]["report_id"] = "2024-09-GSAFAC-0000001235"
    leads = _result(_observations(report, other))["leads"]
    assert len(leads) == 2 and all(len(_visible(lead)) == 2 for lead in leads)
