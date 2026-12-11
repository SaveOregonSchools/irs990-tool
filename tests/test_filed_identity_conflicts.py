import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

import backfill_grant_filer_identities as backfill
import grant_ai_assist_v1 as ai
import grant_filer_names as filer
import grant_identity_conflicts as conflict
import rebuild_irs990_slim_clean as loader
import resolve_grant_recipients as resolver


# Use a plausible identifier. The sequential placeholder is intentionally ignored.
REPORTED = "123456781"
COMPETITOR = "234567890"


def profile(ein, name, subsection, year=2021, street="110 BROADWAY"):
    return resolver.OrgCandidate(ein, name, "", "SALEM", "OR", "97301", street, year, ein+"-"+str(year),
                                 resolver.normalize_name(name), resolver.normalize_address(street), True, subsection)


def outcome(profiles, label, status="", purpose="Operations", donor="987654321"):
    idx = resolver.OrgIndex(enable_fuzzy=False)
    for row in profiles:
        idx.add(row)
    grant = dict(filed_tax_year=2023, grantor_ein=donor, purpose_of_grant_txt=purpose, ircsection_desc=status)
    return conflict.choose(idx, REPORTED, COMPETITOR, grant, resolver.normalize_name(label),
                           "110 BROADWAY", "SALEM", "OR", "97301")


def test_two_eins_need_consistent_primary_evidence():
    university = profile(REPORTED, "Coastal University", 3)
    trust = profile(COMPETITOR, "Coastal University Health Trust", 9)
    assert outcome([university, trust], "Coastal University School of Medicine", "501(c)(3)") == (university, conflict.REPORTED)
    assert outcome([university, trust], "Coastal University School of Medicine")[1] == conflict.HOLD
    assert outcome([university, trust],trust.org_name,"501(c)(9)") == (trust, conflict.CORRECTED)
    assert outcome([university, trust],trust.org_name,"501(c)(3)")[1] == conflict.HOLD
    assert outcome([university, trust],university.org_name,"",donor=REPORTED)[1] == conflict.HOLD
    assert outcome([university, trust],university.org_name,purpose="Fiscal sponsor for Coastal University")[1] == conflict.HOLD
    assert outcome([replace(university,tax_year=2025), trust],university.org_name)[1] == conflict.HOLD
    assert outcome([replace(university,tax_year=2014), trust],university.org_name)[1] == conflict.HOLD
    assert outcome([replace(university, filed_verified=False), trust],university.org_name)[1] == conflict.HOLD
    assert outcome([university, trust, replace(university,ein="345678901")],university.org_name)[1] == conflict.HOLD
    assert outcome([university, replace(trust,org_name=university.org_name,name_norm=university.name_norm)],university.org_name)[1] == conflict.HOLD
    assert outcome([university, replace(trust,subsection=3)],university.org_name)[1] == conflict.HOLD
    assert outcome([university, replace(university,ein=COMPETITOR,address_norm="500 MAIN ST",zip5="02120")],university.org_name)[1] == conflict.HOLD
    assert conflict.grant_subsection("501(c)(3) / 501(c)(4)") is None


def test_source_import_preserves_full_name_real_dba_and_own_tax_class(tmp_path):
    path=tmp_path/"return.xml"
    body="""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2023</TaxYr><Filer>
      <EIN>123456781</EIN><BusinessName><BusinessNameLine1Txt>Coastal University</BusinessNameLine1Txt>
      <BusinessNameLine2Txt>Health Trust</BusinessNameLine2Txt></BusinessName></Filer></ReturnHeader>
      <ReturnData><IRS990><DoingBusinessAsName><BusinessNameLine1Txt>Employee Trust</BusinessNameLine1Txt></DoingBusinessAsName>
      <Organization501cInd organization501cTypeTxt="9">X</Organization501cInd></IRS990>
      <IRS990ScheduleR><RelatedOrganization><Organization501c3Ind>X</Organization501c3Ind>
      <DoingBusinessAsName>Wrong Alias</DoingBusinessAsName></RelatedOrganization></IRS990ScheduleR></ReturnData></Return>"""
    path.write_text(body)
    header=loader.extract_file(str(path))["header"]
    assert header["grant_matching_names"]==("Coastal University Health Trust","Employee Trust")
    assert header["grant_filed_subsection"]==9
    root=ElementTree.fromstring(body.replace(' organization501cTypeTxt="9">X','>1'))
    assert filer.filed_subsection(root) is None
    with closing(sqlite3.connect(":memory:")) as c:
        c.row_factory=sqlite3.Row
        c.execute("CREATE TABLE returns(source_file,"+",".join(backfill.SOURCE_COLUMNS)+")")
        c.execute("INSERT INTO returns VALUES ("+",".join("?" for _ in range(1+len(backfill.SOURCE_COLUMNS)))+")",
                  (str(path),*(header[k] for k in backfill.SOURCE_COLUMNS)))
        assert backfill.refresh(c,tmp_path,eins=[REPORTED])["verified"]==1
        assert backfill.refresh(c,tmp_path,eins=[REPORTED])["previously_verified"]==1
        assert tuple(c.execute(f"SELECT subsection,xml_sha256 FROM {filer.FACTS}").fetchone())==(9,hashlib.sha256(path.read_bytes()).hexdigest())
        c.execute(f"DELETE FROM {filer.FACTS}")
        c.execute("UPDATE returns SET org_name='Changed'")
        with pytest.raises(ValueError,match="differs"):
            backfill.refresh(c,tmp_path,eins=[REPORTED])
        path.unlink()
        assert backfill.refresh(c,tmp_path,eins=[REPORTED])["missing"]==1


def test_no_soft_rule_can_republish_a_held_two_ein_conflict():
    sig={"reported_ein":REPORTED,"first_pass_warning_flags":"reported_ein_name_disagrees;filed_identity_conflict"}
    assert ai.reported_ein_shortcut_decision_row(None,sig,[],allow_contradictions=True)==(None,"needs_filed_identity_evidence")
    assert ai.reported_ein_triage_decision_row(None,sig,[],allow_contradictions=True)==(None,"needs_filed_identity_evidence")
    assert ai.classify_candidate_rule(sig,SimpleNamespace(include_contradictions=True))==("","needs_filed_identity_evidence",0.0)


def test_comparisons_survive_a_changed_legacy_alias_and_are_grant_specific():
    idx=resolver.OrgIndex(enable_fuzzy=False)
    university=profile(REPORTED,"The Board of Trustees of the Coastal University",None,street="110 BROADWAY ST 209 HAB NO MC339")
    council=profile(COMPETITOR,"Engineering Council at Coastal University",3,street="500 FIRST ST")
    idx.add(university)
    idx.add(council)
    key=(REPORTED,"COASTAL UNIVERSITY","110 BROADWAY ST","SALEM","OR","97301")
    idx.comparisons[key]={COMPETITOR}
    grant=dict(filed_tax_year=2023,grantor_ein="987654321",purpose_of_grant_txt="Tuition",ircsection_desc="")
    assert conflict.choose_competing(idx,REPORTED,None,grant,*key[1:])==(university,conflict.REPORTED,{COMPETITOR})
    assert conflict.choose_competing(idx,REPORTED,None,grant,key[1],"DIFFERENT STREET",*key[3:]) is None
    assert conflict.choose_competing(idx,REPORTED,council,dict(grant,grantor_ein=REPORTED),*key[1:])[1]==conflict.HOLD


@pytest.mark.parametrize("remaining", [REPORTED, COMPETITOR])
def test_a_missing_previously_competing_filer_keeps_the_grant_open(remaining):
    idx = resolver.OrgIndex(enable_fuzzy=False)
    idx.add(profile(remaining, "River Trust", 3))
    grant = dict(grant_id=4, filing_id="donor", grantor_name="River Fund", grantor_ein="987654321",
                 recipient_ein=REPORTED, business_name_line1_txt="River Trust", business_name_line2_txt="",
                 recipient_city="SALEM", recipient_state="OR", recipient_zip="97301", recipient_address1="110 BROADWAY",
                 filed_tax_year=2023, tax_year=2023, return_type="990", purpose_of_grant_txt="Operations",
                 ircsection_desc="501(c)(3)", cash_grant_amt=100, non_cash_assistance_amt=0)
    options = resolver.parse_args([])
    first = resolver.resolve_with_options(grant, idx, options)
    # Even before comparison history exists, a different exact name and site
    # cannot silently replace a filed EIN that is missing from the index.
    if remaining == REPORTED:
        assert first.resolved_ein == REPORTED
    else:
        assert (first.resolved_ein, first.match_method) == ("", conflict.HOLD)
    idx.comparisons[resolver.comparison_key(grant)] = {COMPETITOR}
    result = resolver.resolve_with_options(grant, idx, options)
    assert (result.resolved_ein, result.match_method) == ("", conflict.HOLD)
    assert "competing_ein="+COMPETITOR in result.warning_flags


def test_documentary_queue_skips_only_groups_with_every_grant_confirmed(monkeypatch):
    import grant_recipient_source_reviews as reviews
    from test_enhanced_grant_queries import build_fixture_db
    from test_filed_recipient_reviews import materialize

    with closing(build_fixture_db()) as conn:
        conn.row_factory=sqlite3.Row
        reviews.create_schema(conn)
        materialize(conn,1,"123456789")
        for attr,table in (("SIG_TABLE","sigs"),("CAND_TABLE","candidates"),("SIG_GRANT_TABLE","members")):
            monkeypatch.setattr(ai,attr,table)
        conn.execute("CREATE TABLE sigs(signature_hash PRIMARY KEY,total_amount,grant_count,state)")
        conn.execute("CREATE TABLE candidates(signature_hash)")
        conn.execute("CREATE TABLE members(signature_hash,grant_id)")
        conn.execute("INSERT INTO sigs VALUES ('sig-1',100,1,'OR')")
        conn.execute("INSERT INTO candidates VALUES ('sig-1')")
        conn.execute("INSERT INTO members VALUES ('sig-1',1)")
        opts=SimpleNamespace(regenerate=True,state=None,min_total_amount=100,limit=None)
        assert not list(ai.iter_signatures_for_adjudication(conn,opts))
        conn.execute("INSERT INTO members VALUES ('sig-1',2)")
        assert len(list(ai.iter_signatures_for_adjudication(conn,opts)))==1
        conn.execute("DELETE FROM members WHERE grant_id=2")
        conn.execute(f"UPDATE {reviews.TABLE} SET state='needs_review'")
        assert len(list(ai.iter_signatures_for_adjudication(conn,opts)))==1


def test_changed_tax_class_of_the_remote_rival_reopens_the_grant(tmp_path):
    from test_incremental_grant_matching import raw_main, clone_fixture
    prior, staged, full = (tmp_path/name for name in ("prior.db","stage.db","full.db"))
    raw_main(prior)
    with closing(sqlite3.connect(prior)) as c:
        c.row_factory=sqlite3.Row
        for fid,ein,name,street,zipcode,subsection in (
                ("u",REPORTED,"Coastal University","110 BROADWAY","97301",3),
                ("t",COMPETITOR,"Employee Benefit Trust","600 MAIN RD","92111",9)):
            c.execute("INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name,us_address_line1,city,state,zip) VALUES (?,?,2023,'990',?,?,'SALEM','OR',?)",
                      (fid,ein,name,street,zipcode))
            c.execute(f"INSERT INTO {filer.FACTS} VALUES (?,?,?,?)",(fid,ein,subsection,"a"*64))
        c.execute("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,ircsection_desc)
                     VALUES(10,'grantor',?,'Coastal University School of Medicine','110 Broadway','SALEM','OR','97301','501(c)(3)')""",(REPORTED,))
        backfill.capture_comparisons(c)
        c.execute(f"INSERT INTO {conflict.COMPARISONS} VALUES (?,?,?,?,?,?,?,?,?)",
                  (REPORTED,"COASTAL UNIVERSITY SCHOOL OF MEDICINE","110 BROADWAY","SALEM","OR","97301",COMPETITOR,10,"grantor"))
        loader.rebuild_canonical(c);c.commit()
    resolver.main(["--db",str(prior),"--full-refresh","--track-updates"])
    with closing(sqlite3.connect(prior)) as c:
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=10").fetchone()[0]==REPORTED
    clone_fixture(prior,staged)
    with closing(sqlite3.connect(staged)) as c:
        c.execute(f"UPDATE {filer.FACTS} SET subsection=3 WHERE filing_id='t'");c.commit()
    clone_fixture(staged,full)
    resolver.main(["--db",str(staged),"--update-from",str(prior)])
    resolver.main(["--db",str(full),"--full-refresh"])
    with closing(sqlite3.connect(staged)) as c,closing(sqlite3.connect(full)) as ref:
        columns="grant_id,resolved_ein,match_method,warning_flags"
        sql=f"SELECT {columns} FROM grant_recipient_resolved ORDER BY grant_id"
        assert c.execute(sql).fetchall()==ref.execute(sql).fetchall()
        assert c.execute("SELECT match_method FROM grant_recipient_resolved WHERE grant_id=10").fetchone()[0]==conflict.HOLD


def test_new_competing_eins_use_originals_in_the_same_update_and_roll_back_a_bad_source(tmp_path):
    from test_incremental_grant_matching import raw_main, clone_fixture
    xml = tmp_path / "originals"
    xml.mkdir()
    sources = (("trust", REPORTED, "Employer Benefit Plan Number Nine", '<Organization501cInd organization501cTypeTxt="9">X</Organization501cInd>'),
               ("school", COMPETITOR, "Coastal University", "<Organization501c3Ind>X</Organization501c3Ind>"))
    for filing, ein, name, subtype in sources:
        (xml / (filing + ".xml")).write_text(f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2023</TaxYr>
          <Filer><EIN>{ein}</EIN><BusinessName><BusinessNameLine1Txt>{name}</BusinessNameLine1Txt></BusinessName>
          <USAddress><AddressLine1Txt>110 Broadway</AddressLine1Txt><CityNm>Salem</CityNm>
          <StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></USAddress></Filer></ReturnHeader>
          <ReturnData><IRS990>{subtype}</IRS990></ReturnData></Return>""")
    prior, updated, full = (tmp_path / name for name in ("prior.db", "updated.db", "full.db"))
    raw_main(prior)
    with closing(sqlite3.connect(prior)) as c:
        c.row_factory = sqlite3.Row
        loader.load_data(c, [xml], workers=1, chunksize=1, commit_every=1)
        c.execute(f"DELETE FROM {filer.FACTS}")
        loader.rebuild_canonical(c)
        c.commit()
    resolver.main(["--db", str(prior), "--full-refresh", "--track-updates"])
    clone_fixture(prior, updated)
    with closing(sqlite3.connect(updated)) as c:
        c.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt,
             us_city_nm,us_state_abbreviation_cd,us_zip_cd,ircsection_desc) VALUES(?,'grantor',?,'Coastal University',
             '110 Broadway','Salem','OR','97301',?)""", [(10, REPORTED, "501(c)(3)"), (11, REPORTED, "")])
        c.commit()
    clone_fixture(updated, full)
    without_xml = tmp_path / "without-originals.db"
    clone_fixture(updated, without_xml)
    resolver.main(["--db", str(without_xml), "--update-from", str(prior)])
    with closing(sqlite3.connect(without_xml)) as historical, closing(sqlite3.connect(full)) as target:
        historical.row_factory = target.row_factory = sqlite3.Row
        assert historical.execute(f"SELECT count(*) FROM {conflict.COMPARISONS}").fetchone()[0] == 1
        assert historical.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=10").fetchone()[0] == ""
        target.execute("UPDATE grants SET us_address_line1_txt='A different address' WHERE id IN (10,11)")
        backfill.capture_comparisons(target, source=historical)
        assert [r[0] for r in target.execute(f"SELECT street FROM {conflict.COMPARISONS}")] == ["110 BROADWAY"]
        target.rollback()
    args = ["--db", str(updated), "--update-from", str(prior), "--filed-xml-root", str(xml), "--min-free-gib", "0"]
    path = xml / "trust.xml"
    original = path.read_bytes()
    path.write_bytes(original.replace(b"Plan Number Nine", b"Changed Name"))
    with pytest.raises(ValueError, match="differs"):
        resolver.main(args)
    with closing(sqlite3.connect(updated)) as c:
        assert not c.execute("SELECT 1 FROM grant_recipient_resolved WHERE grant_id>=10").fetchone()
        assert not c.execute(f"SELECT 1 FROM {conflict.COMPARISONS}").fetchone()
        assert not c.execute(f"SELECT 1 FROM {filer.FACTS}").fetchone()
    path.write_bytes(original)
    resolver.main(args)
    resolver.main(["--db", str(full), "--full-refresh", "--track-updates", "--filed-xml-root", str(xml), "--min-free-gib", "0"])
    query = "SELECT grant_id,resolved_ein,match_method,warning_flags FROM grant_recipient_resolved ORDER BY grant_id"
    with closing(sqlite3.connect(updated)) as c, closing(sqlite3.connect(full)) as ref:
        actual = c.execute(query).fetchall()
        assert actual == ref.execute(query).fetchall()
        assert [r[1:3] for r in actual[-2:]] == [(COMPETITOR, conflict.CORRECTED), ("", conflict.HOLD)]
        assert c.execute(f"SELECT reported,alternate,example_grant_id FROM {conflict.COMPARISONS}").fetchall() == [(REPORTED, COMPETITOR, 10)]
        assert c.execute(f"SELECT count(*) FROM {filer.FACTS}").fetchone()[0] == 2
    resolver.main(args)


def test_independently_named_candidates_in_the_grant_makers_own_return():
    import grant_filing_disclosures as declarations
    xml=ElementTree.fromstring("""<Return><ReturnData><IRS990ScheduleR>
        <IdRelatedTaxExemptOrgGrp><EIN>123456781</EIN><BusinessName>River Trust</BusinessName></IdRelatedTaxExemptOrgGrp>
        <IdRelatedTaxExemptOrgGrp><EIN>234567890</EIN><BusinessName>Community Fund</BusinessName></IdRelatedTaxExemptOrgGrp>
        </IRS990ScheduleR><IRS990ScheduleI><IdRelatedTaxExemptOrgGrp><EIN>777777777</EIN><BusinessName>Community Fund</BusinessName>
        </IdRelatedTaxExemptOrgGrp></IRS990ScheduleI></ReturnData></Return>""")
    with closing(sqlite3.connect(":memory:")) as c:
        declarations.create_schema(c)
        declarations.store(c,"filing","a"*64,declarations.extract(xml))
        assert len(declarations.snapshot(c))==1
        idx=resolver.OrgIndex(enable_fuzzy=False)
        reported=profile(REPORTED,"River Trust",3)
        actual=profile(COMPETITOR,"Community Fund",3)
        for p in (reported,actual):idx.add(p)
        idx.disclosure_names=declarations.reader(c,resolver.normalize_name)
        grant=dict(filed_tax_year=2023,filing_id="filing",grantor_ein="987654321",purpose_of_grant_txt="General",ircsection_desc="501(c)(3)")
        args=(idx,REPORTED,COMPETITOR,grant,actual.name_norm,"110 BROADWAY","SALEM","OR","97301")
        assert conflict.choose(*args)==(actual,conflict.SCHEDULE_CORRECTED)
        assert conflict.choose(*args[:3],dict(grant,filing_id="other"),*args[4:])[1]==conflict.HOLD
        c.execute(f"UPDATE {declarations.NAMES} SET name='Different Name' WHERE ein=?",(REPORTED,))
        with pytest.raises(ValueError,match="verified source"):
            declarations.snapshot(c)


def test_trustee_geographic_name_and_full_mail_stop_can_confirm_a_reported_ein():
    idx=resolver.OrgIndex(enable_fuzzy=False)
    owner=profile(REPORTED,"The Trustees of Coastal University in the City of Salem",3,street="615 W 131ST ST MC 8741")
    idx.add(owner)
    grant=dict(filed_tax_year=2023,grantor_ein="987654321",purpose_of_grant_txt="Operations",ircsection_desc="501(c)(3)")
    fields=("COASTAL UNIVERSITY","615 W 131ST ST","SALEM","OR","97301")
    assert conflict.known_filed_recipient(idx,REPORTED,grant,*fields)==owner
    assert conflict.known_filed_recipient(idx,REPORTED,grant,fields[0],"616 W 131ST ST",*fields[2:]) is None
    assert conflict.known_filed_recipient(idx,REPORTED,dict(grant,ircsection_desc="501(c)(9)"),*fields) is None


def test_explicit_filed_names_and_donor_declarations_support_short_grant_labels():
    def match(official, dba, filed_address, name, paid_address, declarations, other=None):
        idx = resolver.OrgIndex(enable_fuzzy=False)
        org = replace(profile(REPORTED,official,3,street=filed_address),dba_name=dba)
        idx.add(org)
        if other:
            idx.add(profile(COMPETITOR,other,3,street=filed_address))
        idx.disclosure_names = lambda filing: declarations
        grant = dict(filed_tax_year=2023,filing_id="return",grantor_ein="987654321",purpose_of_grant_txt="Programs",ircsection_desc="501(c)(3)")
        return conflict.corroborated_reported_recipient(idx,REPORTED,grant,name,resolver.normalize_address(paid_address),"SALEM","OR","97301")
    museum = ("River Museum Inc DBA Science Center","Science Center","4301 Lawndale Drive","RIVER MUSEUM","4301 Lawndale")
    assert match(*museum, {})[0].ein == REPORTED
    assert match(*museum, {}, other="River Housing")[0] is None
    assert match(*museum, {COMPETITOR:{"RIVER MUSEUM"}})[0] is None
    assert match(museum[0],"Another Alias",*museum[2:],{})[0] is None
    housing = ("Alder Housing (FKA Local Housing Corporation)","","3460 East Bayshore Road NO 104","ALDER HOUSING","3460 East Bayshore Road STE 104")
    assert match(*housing,{},other="Alder Housing Management") == (None, True)
    assert match(*housing,{REPORTED:{"ALDER HOUSING"}},other="Alder Housing Management")[0].ein == REPORTED
    assert match(*housing,{REPORTED:{"ALDER HOUSING"}},other="Alder Housing")[0] is None
    assert match(*housing[:4],"3460 East Bayshore Road STE 102",{REPORTED:{"ALDER HOUSING"}})[0] is None
    campus = ("Coastal University of Science and Technology","","515 Main Rd 1350 Boulder Hal","COASTAL UNIVERSITY","BOULDER HALL")
    assert match(*campus,{REPORTED:{"COASTAL UNIVERSITY"}})[0].ein == REPORTED
    assert match(*campus[:4],"ANOTHER HALL",{REPORTED:{"COASTAL UNIVERSITY"}})[0] is None


def test_new_donor_evidence_and_a_colocated_claimant_reopen_a_short_name(tmp_path):
    from test_incremental_grant_matching import raw_main, clone_fixture
    import grant_filing_disclosures as declarations
    prior, updated, disputed, full = (tmp_path / p for p in ("prior.db","updated.db","disputed.db","full.db"))
    raw_main(prior)
    def add_filer(c, fid, ein, name):
        c.execute("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name,us_address_line1,city,state,zip)
            VALUES(?,?,2023,'990',?,'3460 Bayshore Road NO 104','SALEM','OR','97301')""", (fid,ein,name))
        c.execute(f"INSERT INTO {filer.FACTS} VALUES(?,?,3,?)",(fid,ein,"a"*64))
    with closing(sqlite3.connect(prior)) as c:
        add_filer(c,"owner",REPORTED,"Alder Housing (FKA Metropolitan Rental Assistance Corporation)")
        add_filer(c,"tenant",COMPETITOR,"Rental Services Corporation")
        c.execute("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt,
            us_city_nm,us_state_abbreviation_cd,us_zip_cd,ircsection_desc) VALUES(10,'grantor',?,'Alder Housing',
            '3460 Bayshore Road STE 104','Salem','OR','97301','501(c)(3)')""",(REPORTED,))
        loader.rebuild_canonical(c)
        c.commit()
    def result(db):
        with closing(sqlite3.connect(db)) as c:
            return c.execute("SELECT resolved_ein,match_method FROM grant_recipient_resolved WHERE grant_id=10").fetchone()
    resolver.main(["--db",str(prior),"--full-refresh","--track-updates"])
    assert result(prior) == (REPORTED, conflict.DONOR_PENDING)
    clone_fixture(prior,updated)
    with closing(sqlite3.connect(updated)) as c:
        declarations.store(c,"grantor","b"*64,[(REPORTED,"Alder Housing","IdRelatedTaxExemptOrgGrp")])
        c.commit()
    resolver.main(["--db",str(updated),"--update-from",str(prior)])
    assert result(updated) == (REPORTED,conflict.DOCUMENTED_REPORTED)
    clone_fixture(updated,disputed)
    with closing(sqlite3.connect(disputed)) as c:
        add_filer(c,"claimant","345678901","Alder Housing (FKA River Valley Corporation)")
        loader.rebuild_canonical(c)
        c.commit()
    clone_fixture(disputed,full)
    resolver.main(["--db",str(disputed),"--update-from",str(updated)])
    resolver.main(["--db",str(full),"--full-refresh","--track-updates"])
    assert result(disputed) == result(full) and result(full)[0] == ""


def test_donor_schedule_confirms_a_university_school_and_distinguishes_a_wrong_ein():
    idx = resolver.OrgIndex(enable_fuzzy=False)
    owner = profile(REPORTED,"Coastal University",3,street="20 Academic Rd")
    trust = profile(COMPETITOR,"Coastal University School of Medicine VEBA Trust",9,street="50 Clinic Ave")
    for p in (owner,trust):
        idx.add(p)
    grant = dict(filed_tax_year=2023,filing_id="return",grantor_ein="987654321",purpose_of_grant_txt="Clinical education",ircsection_desc="501(c)(3)")
    args = (idx,REPORTED,COMPETITOR,grant,"COASTAL UNIVERSITY SCHOOL OF MEDICINE","200 BROADWAY","SALEM","OR","97301")
    idx.disclosure_names = lambda f: {REPORTED:{"COASTAL UNIVERSITY"}}
    assert conflict.choose(*args) == (owner,conflict.SCHOOL_PARENT)
    assert conflict.choose(*args[:3],dict(grant,ircsection_desc=""),*args[4:])[1] == conflict.HOLD
    idx.disclosure_names = lambda f: {REPORTED:{"COASTAL UNIVERSITY"}, "345678901":{"COASTAL UNIVERSITY"}}
    assert conflict.choose(*args)[1] == conflict.HOLD

    idx = resolver.OrgIndex(enable_fuzzy=False)
    wrong = profile(REPORTED,"Regional Housing Ministries",3,street="500 Other Rd")
    actual = profile(COMPETITOR,"Coastal Communities",3)
    for p in (wrong,actual):
        idx.add(p)
    args = (idx,REPORTED,COMPETITOR,grant,"COASTAL COMMUNITIES","110 BROADWAY","SALEM","OR","97301")
    idx.disclosure_names = lambda f: {REPORTED:{"REGIONAL HOUSING MINISTRIES"}}
    assert conflict.choose(*args) == (actual,conflict.OTHER_NAMED)
    idx.add(replace(wrong,address_norm=actual.address_norm))
    assert conflict.choose(*args)[1] == conflict.HOLD
    idx.disclosure_names = lambda f: {COMPETITOR:{"COASTAL COMMUNITIES"}}
    assert conflict.choose(*args)[1] == conflict.HOLD


def test_university_foundation_payment_requires_the_statutory_recipient_and_the_same_premises():
    idx = resolver.OrgIndex(enable_fuzzy=False)
    owner = profile(REPORTED,"The Board of Trustees of Coastal University",None,street="506 S Wright St 209 HAB NO MC339")
    council = profile(COMPETITOR,"Engineering Council at Coastal University",3,street="100 Engineering Rd")
    for p in (owner,council):
        idx.add(p)
    grant = dict(filed_tax_year=2023,grantor_ein="987654321",grantor_name="Coastal University Foundation",
                 purpose_of_grant_txt="Support for the Coastal University",ircsection_desc="501(c)(3)")
    args = (idx,REPORTED,COMPETITOR,grant,"COASTAL UNIVERSITY","506 S WRIGHT ST 108 ADMIN","SALEM","OR","97301")
    assert conflict.choose(*args) == (owner,conflict.UNIVERSITY_SUPPORT)
    assert conflict.choose(*args[:3],dict(grant,grantor_name="Regional Foundation"),*args[4:])[1] == conflict.HOLD
    assert conflict.choose(*args[:3],dict(grant,purpose_of_grant_txt="Student engineering program"),*args[4:])[1] == conflict.HOLD
    assert conflict.choose(*args[:5],"507 S WRIGHT ST 108 ADMIN",*args[6:])[1] == conflict.HOLD
    idx.add(replace(council,address_norm="506 S WRIGHT ST"))
    assert conflict.choose(*args)[1] == conflict.HOLD
