import sqlite3
from contextlib import closing

import pytest

from grant_final_stage import prepare_batch, pending, finish
from grant_review_journal import journal


def original(grant_id=1):
    return dict(verified=True, ids=[grant_id], signature="unchanged", amount=1, xml_amount=1,
                grants=[dict(id=grant_id, verified=True, reported="", donor="A", filing="F",
                             canonical="F", name1="West Creek School District", xml_sha256="input")])


def test_no_lookup_or_model_for_public_body_and_skip_when_unchanged(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,filer_ein,
            filed_payee_source,recipient_person_nm,foreign_country_cd,foreign_address_line1_txt,
            foreign_city_nm,ircsection_desc,foreign_province_or_state_nm,foreign_postal_cd);
            INSERT INTO grants VALUES(1,'F','A',NULL,NULL,NULL,NULL,NULL,'GOV',NULL,NULL);""")
        originals = {"G1": original()}
        stage = prepare_batch(db, None, None, None, originals, None, None)
        assert not stage["records"] and stage["decisions"]["G1"]["level"] == "F"
        stamps, reasons = pending(tmp_path, originals, stage, {"generation": 1})
        assert reasons == {"G1": ["new_group"]}
        with pytest.raises(ValueError):
            finish(tmp_path, "run", stamps, reasons, {})
        finish(tmp_path, "run", stamps, reasons, stage["decisions"])
        assert not pending(tmp_path, originals, stage, {"generation": 1})[1]
        with pytest.raises(ValueError):
            finish(tmp_path, "stale", stamps, reasons, stage["decisions"])
        with journal(tmp_path) as ledger:
            assert ledger.execute("SELECT count(*) FROM review").fetchone()[0] == 1
        with pytest.raises(ValueError):
            prepare_batch(db, None, None, None, {"A": original(), "B": original()}, None, None)
