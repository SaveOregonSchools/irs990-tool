import sqlite3
from contextlib import closing

import pytest

import grant_ai_assist_v1 as ai
import grant_person_groups as groups
import grant_review_evidence as evidence
import rebuild_irs990_slim_clean as loader
import resolve_grant_recipients as resolver


def grant(**overrides):
    return {**dict.fromkeys(groups.SOURCE_COLUMNS), "recipient_person_nm": "Neighborhood Museum",
            "us_address_line1_txt": "123 Main Street", "us_city_nm": "Salem",
            "us_state_abbreviation_cd": "or", "us_zip_cd": "97301", **overrides}


def test_person_key_uses_actual_source_name_site_and_source_kind():
    key = groups.person_signature_from_grant(grant())
    assert key == groups.person_signature_from_grant(grant(recipient_person_nm=" NEIGHBORHOOD  MUSEUM ",
                                                          us_address_line1_txt="123 Main St", us_zip_cd="97301-1234"))
    assert key != ai.signature_from_parts("", "NEIGHBORHOOD MUSEUM", "123 MAIN ST", "SALEM", "OR", "97301", "US")
    for variation in (dict(recipient_person_nm="Other Museum"), dict(us_address_line2_txt="Suite 3"),
                      dict(recipient_ein="121234567"), dict(us_state_abbreviation_cd="WA")):
        assert key != groups.person_signature_from_grant(grant(**variation))
    assert groups.person_signature_from_grant(grant(business_name_line2_txt="Actual business")) is None
    assert groups.person_signature_from_grant(grant(recipient_person_nm="  ")) is None
    overseas = grant(us_state_abbreviation_cd=None, foreign_address_line1_txt="100 Market Street",
                     foreign_city_nm="Toronto", foreign_country_cd="CA", foreign_postal_cd="M1A 2C3")
    assert groups.person_signature_from_grant(overseas) != groups.person_signature_from_grant(
        dict(overseas, foreign_postal_cd="M2A 1C3"))
    assert groups.person_signature_from_grant(grant(recipient_person_nm="李")) != groups.person_signature_from_grant(
        grant(recipient_person_nm="王"))


@pytest.fixture
def stage(tmp_path, monkeypatch):
    db = tmp_path / "staged.db"
    work = tmp_path / "work.db"
    for name in ("GRANT_WORK_DB_PATH", "GRANT_WORK_SIDECAR_ENABLED", "ORG_IDENTITY_TABLE", "ORG_TOKEN_TABLE",
                 "ORG_IDENTITY_FTS_TABLE", "SIG_TABLE", "SIG_GRANT_TABLE", "CAND_TABLE", "CAND_RUN_TABLE"):
        monkeypatch.setattr(ai, name, getattr(ai, name))
    with closing(sqlite3.connect(db)) as c:
        loader.build_schema(c)
        c.execute("INSERT INTO returns (filing_id,ein,tax_year,return_type,org_name) VALUES ('f','123123123',2024,'990','Grantor')")
        c.executemany("""INSERT INTO grants (id,filing_id,recipient_person_nm,recipient_ein,
            filed_payee_source,filed_payee_group,filed_payee_ordinal,business_name_line1_txt,
            us_address_line1_txt,us_address_line2_txt,cash_grant_amt)
            VALUES (?,'f',?,?,'RecipientPersonNm','GrantsPaid',?,?, '100 Main St',?,100)""",
            [(1,'Museum',None,1,None,None),(2,'School',None,2,None,None),
             (3,' Museum ',None,3,None,None),(4,'Museum',None,4,None,'Suite 2'),
             (5,'Real person',None,5,'Named Business',None),
             (6,'Museum','999812345',6,None,None)])
        loader.rebuild_canonical(c)
        c.commit()
    resolver.main(["--db",str(db),"--full-refresh"])
    args = ["build-signatures","--db",str(db),"--work-db",str(work),"--full-refresh"]
    assert ai.main(args) == 0
    return db, work, args


def test_monthly_signature_build_regroups_and_keeps_person_members_out_of_ai(stage):
    db, work, args = stage

    def memberships():
        with closing(sqlite3.connect(work)) as c:
            return dict(c.execute(f"SELECT grant_id,signature_hash FROM {groups.MEMBERS}"))
    old = memberships()
    assert old.keys()=={1,2,3,4,6} and old[1]==old[3] and len(set(old.values()))==4
    with closing(sqlite3.connect(work)) as c:
        assert set(i for i, in c.execute("SELECT grant_id FROM grant_recipient_signature_grant")).isdisjoint(old)
    with closing(sqlite3.connect(db)) as c:
        c.row_factory = sqlite3.Row
        assert ai.reported_grant_signature(evidence.displayed_example(c.execute(evidence.RAW_QUERY,(1,)).fetchone())) == 'SIG_'+old[1].hex()
        c.execute("UPDATE grants SET recipient_person_nm='Other Museum' WHERE id=1")
        c.execute("DELETE FROM grants WHERE id=4")
        c.commit()
    ai.main(args)
    new = memberships()
    assert new.keys()=={1,2,3,6} and new[1]!=old[1] and new[3]==old[3]


def test_partial_repair_preserves_original_decision_but_never_applies_it_to_person(stage):
    db, work, args = stage
    with closing(ai.connect(str(db))) as c:
        old = c.execute(f"SELECT signature_hash FROM {ai.SIG_GRANT_TABLE} WHERE grant_id=5").fetchone()[0]
        c.execute(f"INSERT INTO {ai.SIG_GRANT_TABLE} VALUES (?,6)", (old,))
        c.execute(f"UPDATE {ai.SIG_TABLE} SET grant_count=2,total_amount=200 WHERE signature_hash=?", (old,))
        ai.create_decision_schema(c)
        ai.create_candidate_schema(c)
        c.execute(f"INSERT INTO {ai.CAND_TABLE}(signature_hash,candidate_id,candidate_rank,ein) VALUES (?,'C1',1,'204567891')",(old,))
        c.execute(f"""INSERT INTO {ai.DECISION_TABLE}(signature_hash,decision,selected_ein,selected_name,
            confidence,auto_accept,validation_status,model) VALUES (?,'SELECT_CANDIDATE',
            '204567891','Some Other Institution',1,1,'ok','legacy_model')""",(old,))
        ai.create_applied_schema_and_view(c)
        c.executemany(f"""INSERT INTO {ai.APPLIED_TABLE}(grant_id,signature_hash,selected_ein,model)
                          VALUES (?,?,'204567891','legacy_model')""", [(5,old),(6,old)])
        # Simulate an old row containing only Unicode or ASCII whitespace in the business fields.
        c.execute("UPDATE grants SET business_name_line1_txt=?,business_name_line2_txt=? WHERE id=6",
                  ("\t", "\u00a0"))
        c.commit()
        options = ai.build_parser().parse_args(["adjudicate","--regenerate"])
        assert not list(ai.iter_signatures_for_adjudication(c, options))
        select, params = ai._applied_source_sql(None, conn=c)
        assert [r[0] for r in c.execute(select,params)] == [5]
        assert c.execute(f"SELECT final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=6").fetchone()[0] != "204567891"
        # Another row was corrected from person-only to the business field.
        c.execute("""UPDATE grants SET business_name_line1_txt='New Named Organization',recipient_person_nm=NULL,
                  filed_payee_source=NULL,filed_payee_group=NULL,filed_payee_ordinal=NULL WHERE id=1""")
        c.commit()
    resolver.main(["--db",str(db),"--full-refresh"])
    limited = args[:-1] + ["--min-grant-id","100"]
    assert ai.main(limited) == 0
    assert ai.main(limited) == 0
    with closing(ai.connect(str(db))) as c:
        assert not c.execute(f"SELECT 1 FROM {ai.DECISION_TABLE} WHERE signature_hash=?",(old,)).fetchone()
        assert not c.execute(f"SELECT 1 FROM {ai.APPLIED_TABLE} WHERE signature_hash=?",(old,)).fetchone()
        assert c.execute(f"SELECT count(*) FROM {evidence.QUARANTINED} WHERE signature_hash=?",(old,)).fetchone()[0] == 1
        assert dict(c.execute(f"SELECT grant_id,signature_hash FROM {ai.SIG_GRANT_TABLE}")).keys() == {1,5}
        assert not c.execute(f"SELECT 1 FROM grant_work.{groups.MEMBERS} WHERE grant_id=1").fetchone()
        assert c.execute(f"SELECT grant_count,total_amount FROM {ai.SIG_TABLE} WHERE signature_hash=?",(old,)).fetchone()[:] == (1,100)
