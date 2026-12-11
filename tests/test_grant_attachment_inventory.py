"""Private foundation attachment references, using only local tiny fixtures."""

import hashlib

import pytest

from grant_attachment_inventory import inventory


def _example(folder, *, declared="0", total=150, docs="", extra="", other="SAMPLE COMMUNITY SCHOOL"):
    fid = "202513219349102881_public"
    raw = f"""<Return xmlns="http://www.irs.gov/efile">
      <ReturnHeader binaryAttachmentCnt="{declared}"><TaxYr>2023</TaxYr>
        <TaxPeriodEndDt>2024-06-30</TaxPeriodEndDt><Filer><EIN>873217809</EIN></Filer></ReturnHeader>
      <ReturnData><IRS990PF>
        <StatementsRegardingActyGrp><ChangesToArticlesOrBylawsInd
            referenceDocumentId="BinaryAttach BinaryAttachN1">false</ChangesToArticlesOrBylawsInd>
        </StatementsRegardingActyGrp>
        <SupplementaryInformationGrp>
          <GrantOrContributionPdDurYrGrp><RecipientBusinessName>
              <BusinessNameLine1Txt>STATEMENT 30A</BusinessNameLine1Txt></RecipientBusinessName>
              <GrantOrContributionPurposeTxt>SEE STATEMENT 30a</GrantOrContributionPurposeTxt>
              <Amt>100</Amt></GrantOrContributionPdDurYrGrp>
          <GrantOrContributionPdDurYrGrp><RecipientBusinessName>
              <BusinessNameLine1Txt>{other}</BusinessNameLine1Txt></RecipientBusinessName>
              <Amt>50</Amt></GrantOrContributionPdDurYrGrp>
          <TotalGrantOrContriPdDurYrAmt>{total}</TotalGrantOrContriPdDurYrAmt>
          <GrantOrContriApprvFutGrp><Amt>5000</Amt></GrantOrContriApprvFutGrp>
        </SupplementaryInformationGrp>{extra}
      </IRS990PF>{docs}</ReturnData></Return>""".encode()
    path = folder / (fid + ".xml")
    path.write_bytes(raw)
    row = dict(id=45, year=2023, ordinal=1, cash=100, donor="873217809", verified=True,
               purpose="SEE STATEMENT 30a", name1="STATEMENT 30A", name2=None,
               filing=fid, canonical=fid, path=path.name, xml_sha256=hashlib.sha256(raw).hexdigest())
    return row, {"pilot": {"G7": {"grants": [row]}}}


def test_paid_totals_named_siblings_and_dangling_binary_attribute(tmp_path):
    row, cohort = _example(tmp_path)
    before = list(tmp_path.iterdir())
    result = inventory(tmp_path, cohort)
    assert list(tmp_path.iterdir()) == before
    doc = result["filings"][row["filing"]]
    assert doc["calculated_paid_total"] == doc["stated_paid_total"] == 150
    assert doc["totals_reconcile"] and not doc["flags"]
    assert doc["binary_declared"] == 0 and doc["binary_references"]
    assert not doc["binary_elements"] and not doc["inline_indicators"]
    assert doc["payment_rows"][1]["name"] == "SAMPLE COMMUNITY SCHOOL"
    counts = result["summary"]
    assert counts["named_rows"] == 1 and counts["named_dollars"] == 50
    assert counts["verified_placeholder_dollars"] == 100 and counts["unresolved"] == 1
    assert counts["local_companions"] == 0


def test_sidecars_and_inline_explanations_are_leads_only(tmp_path):
    row, cohort = _example(tmp_path, declared="1", total=165,
                           docs='<BinaryAttachment documentId="X"/><GrantsStatement documentId="Y"/>')
    linked = tmp_path / (row["filing"] + "_supp.pdf")
    linked.write_bytes(b"local attachment")
    sub = tmp_path / "attachments"
    sub.mkdir()
    (sub / "873217809_202406_990pf.pdf").write_bytes(b"fiscal year report")
    (sub / "873217809_202106_990pf.pdf").write_bytes(b"wrong year")
    doc = inventory(tmp_path, cohort)["filings"][row["filing"]]
    assert {f["path"] for f in doc["companion_files"]} == {
        str(linked), str(sub / "873217809_202406_990pf.pdf")}
    assert all(f["sha256"] for f in doc["companion_files"])
    assert set(doc["flags"]) == {"paid_total_mismatch", "binary_review", "inline_review", "companion_review"}
    assert doc["totals_reconcile"] is False
    assert inventory(tmp_path, cohort)["summary"]["unresolved"] == 1


def test_multiple_references_count_a_filing_only_once(tmp_path):
    row, cohort = _example(tmp_path, other="ATTACHMENT 21")
    second = dict(row, ordinal=2, id=50, cash=50, name1="ATTACHMENT 21", purpose="")
    cohort["pilot"]["G8"] = {"grants": [second]}
    summary = inventory(tmp_path, cohort)["summary"]
    assert summary["groups"] == summary["verified"] == 2
    assert summary["filings"] == 1 and summary["verified_placeholder_dollars"] == 150
    cohort["pilot"]["G9"] = {"grants": [second]}
    with pytest.raises(ValueError, match="duplicate_attachment_target"):
        inventory(tmp_path, cohort)


@pytest.mark.parametrize("change", [
    {"cash": 102}, {"ordinal": 3}, {"year": 2022}, {"donor": "413198362"}, {"verified": False},
    {"xml_sha256": "altered"}, {"path": "../outside.xml"}, {"purpose": "A different statement"},
])
def test_invalid_or_inaccessible_sources_stay_unresolved(tmp_path, change):
    row, cohort = _example(tmp_path)
    row.update(change)
    result = inventory(tmp_path, cohort)
    assert result["unresolved_refs"][0]["flags"]
    assert result["summary"]["unresolved"] == 1
    assert result["summary"]["verified"] == 0
    assert result["summary"]["verified_placeholder_dollars"] == 0
