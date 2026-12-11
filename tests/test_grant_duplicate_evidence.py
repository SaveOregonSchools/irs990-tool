from pathlib import Path
import sqlite3

import pytest
from grant_review_years import repeated_payment, _NO_AMOUNT


@pytest.mark.parametrize("bad",["","amount","purpose","selector","reversal","missing","single","mixed"])
def test_repeat_fails_closed(tmp_path,bad):
    db=sqlite3.connect(":memory:")
    db.executescript("""
    CREATE TABLE returns(filing_id,source_file,ein,tax_year);
    CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id);
    CREATE TABLE grants(id,filing_id,recipient_ein,filer_ein,cash_grant_amt,non_cash_assistance_amt,
        business_name_line1_txt,business_name_line2_txt,us_address_line1_txt,us_address_line2_txt,
        us_city_nm,us_state_abbreviation_cd,us_zip_cd,purpose_of_grant_txt,filed_payee_ordinal);
    INSERT INTO returns VALUES('fid','fid.xml','123456789',2021);
    INSERT INTO canonical_by_ein_year VALUES('123456789',2021,'fid');""")
    amt=-20 if bad=="reversal" else 20
    entries=""
    for i in (1,2):
        db.execute("INSERT INTO grants VALUES(?, 'fid','223456789','123456789',?,?,'City Library',NULL,"
                   "'1 Main St',NULL,'Denver','CO','80202',?,?)",
                   (i,amt,-1 if bad=="mixed" else None,str(i),3 if bad=="selector" else None))
        val=21 if bad=="amount" or (i==2 and bad=="single") else amt
        why="other" if bad=="purpose" else str(i)
        if bad=="missing" and i==2:continue
        entries+=f"""<RecipientTable><RecipientEIN>223456789</RecipientEIN>
        <RecipientBusinessName><BusinessNameLine1Txt>City Library</BusinessNameLine1Txt></RecipientBusinessName>
        <USAddress><AddressLine1Txt>1 Main St</AddressLine1Txt><CityNm>Denver</CityNm>
        <StateAbbreviationCd>CO</StateAbbreviationCd><ZIPCd>80202</ZIPCd></USAddress>
        <CashGrantAmt>{val}</CashGrantAmt>{'<NonCashAssistanceAmt>-1</NonCashAssistanceAmt>' if bad=='mixed' else ''}
        <PurposeOfGrantTxt>{why}</PurposeOfGrantTxt></RecipientTable>"""
    (tmp_path/"fid.xml").write_text(f"""<Return><ReturnHeader><TaxYr>2021</TaxYr>
    <Filer><EIN>123456789</EIN></Filer></ReturnHeader><ReturnData><IRS990ScheduleI>
    {entries}</IRS990ScheduleI></ReturnData></Return>""")
    row=dict(id=1,filing="fid",donor="123456789",year=2021,ein="223456789",
             place="CO80202|DENVER|1 MAIN ST",label="CITY LIBRARY")
    answer=repeated_payment(db,tmp_path.resolve(),row)
    db.close()
    if not bad:assert answer["ordinal"]==1 and answer["repeated"]
    elif bad=="reversal":assert answer is _NO_AMOUNT
    else:assert answer is None
