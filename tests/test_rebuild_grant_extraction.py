from pathlib import Path
from xml.etree import ElementTree

from rebuild_irs990_slim_clean import extract_file, extract_paid_grants


GRANT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Return returnVersion="2024v5.5">
  <ReturnHeader>
    <ReturnTypeCd>990</ReturnTypeCd>
    <TaxYr>2024</TaxYr>
    <TaxPeriodEndDt>2024-12-31</TaxPeriodEndDt>
    <Filer>
      <EIN>111111111</EIN>
      <BusinessName>
        <BusinessNameLine1Txt>Grant Fixture Org</BusinessNameLine1Txt>
      </BusinessName>
    </Filer>
  </ReturnHeader>
  <ReturnData>
    <IRS990 />
    <IRS990ScheduleI>
      <RecipientTable />
      <RecipientTable>
        <CashGrantAmt>0</CashGrantAmt>
      </RecipientTable>
      <RecipientTable>
        <RecipientBusinessName>
          <BusinessNameLine1Txt>Zero Cash Recipient</BusinessNameLine1Txt>
        </RecipientBusinessName>
        <CashGrantAmt>0</CashGrantAmt>
        <NonCashAssistanceAmt>250</NonCashAssistanceAmt>
      </RecipientTable>
      <RecipientTable>
        <CashGrantAmt>0</CashGrantAmt>
        <PurposeOfGrantTxt>Zero-dollar award record</PurposeOfGrantTxt>
      </RecipientTable>
      <RecipientTable>
        <RecipientBusinessName>
          <BusinessNameLine1Txt>Amount Not Reported</BusinessNameLine1Txt>
        </RecipientBusinessName>
        <PurposeOfGrantTxt>Amount intentionally absent</PurposeOfGrantTxt>
      </RecipientTable>
    </IRS990ScheduleI>
  </ReturnData>
</Return>
"""


def test_grant_extraction_rejects_empty_and_zero_only_recipient_placeholders(
    tmp_path: Path,
) -> None:
    xml_path = tmp_path / "GRANT1_public.xml"
    xml_path.write_text(GRANT_XML, encoding="utf-8")

    grants = extract_file(str(xml_path))["grants"]

    assert len(grants) == 3
    by_name = {row["business_name_line1_txt"]: row for row in grants}

    named_zero = by_name["Zero Cash Recipient"]
    assert named_zero["cash_grant_amt"] == 0
    assert named_zero["non_cash_assistance_amt"] == 250

    purpose_zero = next(
        row for row in grants if row["purpose_of_grant_txt"] == "Zero-dollar award record"
    )
    assert purpose_zero["cash_grant_amt"] == 0

    missing_amount = by_name["Amount Not Reported"]
    assert missing_amount["cash_grant_amt"] is None
    assert missing_amount["non_cash_assistance_amt"] is None
    assert purpose_zero["filed_payee_source"] == "no_named_payee"
    assert purpose_zero["filed_payee_ordinal"] == 4
    assert "filed_payee_source" not in named_zero


def test_preserves_paid_person_name_and_its_filed_ordinal(tmp_path):
    groups = """<RecipientTable><RecipientPersonNm>Filed Payee</RecipientPersonNm></RecipientTable>
        <RecipientTable><RecipientPersonNm>Representative</RecipientPersonNm><RecipientEIN>222222222</RecipientEIN>
        <CashGrantAmt>125</CashGrantAmt></RecipientTable>"""
    xml = tmp_path / "PERSON.xml"
    xml.write_text(GRANT_XML.replace("<RecipientTable />", groups))
    first, second = extract_file(str(xml))["grants"][:2]
    assert (first["filed_payee_source"], first["recipient_person_nm"], first["filed_payee_group"],
            first["filed_payee_ordinal"]) == ("RecipientPersonNm", "Filed Payee", "RecipientTable", 1)
    assert first["business_name_line1_txt"] is None and first["cash_grant_amt"] is None
    assert second["recipient_person_nm"] == "Representative" and second["recipient_ein"] == "222222222"


def test_paid_grant_tag_aliases_follow_filed_order_and_keep_amount_fallback():
    xml = ElementTree.fromstring("""<Groups xmlns="urn:irs">
      <RecipientTable><EIN> </EIN><Related><EIN>111111111</EIN></Related>
        <RecipientEIN>222222222</RecipientEIN>
        <RecipientBusinessName><BusinessNameLine1Txt> Example Org </BusinessNameLine1Txt></RecipientBusinessName>
        <BusinessNameLine1Txt>Later name</BusinessNameLine1Txt>
        <GrantOrContributionPurposeTxt> Filed purpose </GrantOrContributionPurposeTxt><PurposeOfGrantTxt>Later</PurposeOfGrantTxt>
        <ZipCd>01234</ZipCd><ZIPCd>99999</ZIPCd>
        <CashGrantAmt>invalid</CashGrantAmt><CashGrantAmt>90</CashGrantAmt><Amt>1,250</Amt>
        <NonCashAssistanceAmt>invalid</NonCashAssistanceAmt>
      </RecipientTable>
      <RecipientTable><Amt>99</Amt><CashGrantAmt>0</CashGrantAmt><PurposeOfGrantTxt>Purpose</PurposeOfGrantTxt></RecipientTable>
    </Groups>""")
    first, second = extract_paid_grants(list(xml), {"filing_id": "f", "ein": "9", "org_name": "Donor"})
    assert first["recipient_ein"] == "111111111"
    assert first["business_name_line1_txt"] == "Example Org"
    assert first["us_zip_cd"] == "01234"
    assert first["purpose_of_grant_txt"] == "Filed purpose"
    assert first["cash_grant_amt"] == 1250 and first["non_cash_assistance_amt"] is None
    assert second["cash_grant_amt"] == 0 and second["filed_payee_ordinal"] == 2
    assert "amount_fallback" not in first and "amount_fallback" not in second
