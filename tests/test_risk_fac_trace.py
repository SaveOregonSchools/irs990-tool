"""Program links in the audit leads use the exact, report-local finding rows."""

from queries import _risk_queue as queue
from queries import fraud_risk_dashboard as dashboard


def _report(report_id="2024-12-GSAFAC-0000000001", **fields):
    return dict(report_id=report_id, general=dict(report_id=report_id, audit_year=2024, is_public=True),
                ein_match="primary_ein", **fields)


def _lead(report):
    items = dashboard._external_indicators(dict(fac=dict(status="ok", reports=[report])), [])
    score, (lead,) = queue.prepare(items, [])
    assert score == lead["points"]
    return lead


def _award(reference, name):
    return dict(award_reference=reference, federal_program_name=name, federal_agency_prefix="84",
                federal_award_extension="010A", amount_expended=500000)


def test_repeat_flags_and_records_survive_print_and_export_without_new_points():
    report = _report(
        findings=[dict(reference_number="2024-007", award_reference="AWARD-0012",
                       type_requirement="B AND M", prior_finding_ref_numbers="2023-002",
                       is_questioned_costs=True, is_repeat_finding=True)],
        federal_awards=[_award("AWARD-0012", "School <test>")],
        corrective_action_plans=[dict(finding_ref_number="2024-007", planned_action="GSA_MIGRATION")],
    )
    lead = _lead(report)
    assert lead["points"] == 9 and lead["track"] == "Investigate"
    assert lead["tables"][1]["rows"][0]["marks"] == {1: "check"}
    assert "plan not in loaded detail" in lead["evidence"]
    result = dict(leads=[lead], ein="123456789", org_name="Fixture")
    (row,) = queue.export(result)
    assert len(row) == len(queue.HEADERS)
    export = dict(zip(queue.HEADERS, row))
    text = export["evidence_by_period"]
    assert "500000" not in text and "$500,000" not in text
    assert "do not measure loss" in export["explanations"]
    assert "management decision" in export["next_step"]
    for print_mode in (True, False):
        html = queue.render(result, print_mode)
        assert "School &lt;test&gt;" in html and "School <test>" not in html
        for label in ["2024-007", "AWARD-0012", "ALN 84.010A", "Prior 2023-002", "Questioned costs",
                      "Repeat finding", "Invoices, payroll", "Subaward agreements"]:
            assert label in html and label in text


def test_flags_remain_separate_for_two_awards_under_one_finding():
    report = _report(
        findings=[dict(reference_number="2024-001", award_reference="AWARD-0001", is_repeat_finding=True),
                  dict(reference_number="2024-001", award_reference="AWARD-0002", is_questioned_costs=True),
                  dict(reference_number="2024-002", award_reference="AWARD-0002", is_repeat_finding=True,
                       type_requirement="I", is_material_weakness=True)],
        federal_awards=[_award("AWARD-0001", "First"), _award("AWARD-0002", "Second")],
    )
    lead = _lead(report)
    assert lead["points"] == 20
    first, second, third = lead["tables"][1]["rows"]
    assert [first["label"], second["label"], third["label"]] == ["2024-001", "2024-001", "2024-002"]
    assert "First" in first["cells"][0] and first["cells"][1] == "Repeat finding"
    assert "Second" in second["cells"][0] and second["cells"][1] == "Questioned costs"
    assert not first["marks"] and not second["marks"] and third["marks"] == {1: "check"}
    assert "Bids" in third["cells"][3]
    assert "2024-001 (award AWARD-0001," in lead["evidence"]
    html = dashboard._fac_finding_rows([report])
    assert "AWARD-0001 · Repeat finding" in html and "AWARD-0002 · Questioned costs" in html
    report["ein_match"] = "additional_ein"
    lead = _lead(report)
    assert lead["track"] == "Research" and lead["points"] == 0 and "consolidated" in lead["alternative"]


def test_missing_conflicting_and_historic_keys_do_not_guess_a_program_or_plan():
    refs = ["", "GSA_MIGRATION", "AWARD-0001", "AWARD-0002", "AWARD-0003"]
    report = _report(
        findings=[dict(award_reference=ref, reference_number="GSAMIGRATION", type_requirement="N/A",
                       is_repeat_finding=True) for ref in refs],
        federal_awards=[_award(ref, "Unreliable") for ref in refs[:3]] + [
            _award("AWARD-0001", "Other"), dict(_award("AWARD-0002", "Another report"), report_id="different")],
        corrective_action_plans=[dict(finding_ref_number="GSAMIGRATION", planned_action="Unlinked")],
    )
    lead = _lead(report)
    rows = lead["tables"][1]["rows"]
    assert len(rows) == len(refs) and all(row["label"] == "Unnumbered" for row in rows)
    assert all(row["cells"][3] == "Finding criteria and supporting records" for row in rows)
    assert "Ambiguous" in rows[2]["cells"][0]
    assert all("Program unresolved" in row["cells"][0] for row in rows[:2] + rows[3:])
    assert "plan on file" not in lead["evidence"] and "GSA_MIGRATION" not in str(rows)
    report["general"]["source_era"] = "historic"
    report["federal_awards"] = [_award("AWARD-0003", "Wrong legacy key")]
    assert "Wrong legacy key" not in str(_lead(report)["tables"])


def test_same_award_reference_reused_across_reports_is_scoped_to_its_own_audit():
    reports = [_report(str(index), findings=[dict(reference_number="1", award_reference="AWARD-0001",
                                                    is_material_weakness=True)],
                       federal_awards=[_award("AWARD-0001", name)]) for index, name in enumerate(["First", "Second"])]
    items = dashboard._external_indicators(dict(fac=dict(status="ok", reports=reports)), [])
    assert [i["tables"][1]["rows"][0]["cells"][0] for i in items] == [
        "AWARD-0001 · ALN 84.010A · First", "AWARD-0001 · ALN 84.010A · Second"]


def test_mismatched_finding_cannot_change_score_or_supply_text_for_another_report():
    report = _report(findings=[dict(reference_number="foreign", report_id="elsewhere",
                                    is_material_weakness=True, is_repeat_finding=True)])
    assert dashboard._external_indicators(dict(fac=dict(status="ok", reports=[report])), []) == []
    assert not dashboard._fac_finding_rows([report])
    report["federal_awards"] = [dict(_award("AWARD-0001", "Unrelated"), report_id="elsewhere")]
    panel = dashboard._external_panel(dict(fac=dict(status="ok", reports=[report])), "local")
    assert "2 rows omitted" in panel and "Unrelated" not in panel
    report["findings"].append(dict(reference_number="local", award_reference="UNKNOWN_AWARD",
                                   is_questioned_costs=True, is_other_matters=True))
    report["federal_awards"] = [_award("UNKNOWN_AWARD", "Unverified")]
    report["findings_text"] = [dict(finding_ref_number="local", report_id="elsewhere", finding_text="Wrong text")]
    lead = _lead(report)
    assert lead["points"] == 9 and "foreign" not in lead["evidence"]
    assert "Unverified" not in str(lead["tables"]) and "Other matters" in str(lead["tables"])
    html = dashboard._fac_finding_rows([report])
    assert "Wrong text" not in html and "No matching narrative" in html
