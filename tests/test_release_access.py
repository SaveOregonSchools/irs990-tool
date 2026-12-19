"""Monthly rehearsal runs without service credentials or a reachable identity provider."""
from pathlib import Path
import subprocess
import sys

import pytest

import release_bundle as bundle
from test_grant_app_review import staged
from test_monthly_update import sealed


def test_probe_uses_only_verified_database_set_and_no_web_settings(tmp_path, monkeypatch):
    _, manifest = sealed(tmp_path, monkeypatch)
    installed = {
        "IRS_ACCESS_MODE": "usermgr",
        "IRS_USERMGR_RECHECK_KEY_FILE": "private",
        "IRS_USERMGR_ORIGIN": "https://manager.invalid",
        "IRS_APP_ORIGIN": "https://manager.invalid",
        "IRS_AUTH_DIR": "legacy",
        "USERMGR_KEY_FILE": "private",
        "PYTHONPATH": "unrelated",
        "SAM_API_KEY": "private",
    }
    for name, value in installed.items():
        monkeypatch.setenv(name, value)
    for name in (bundle.ENV | bundle.FIELD_ENV).values():
        monkeypatch.setenv(name, "unrelated")
    monkeypatch.setenv("IRS_XML_INVENTORY_PATH", str(tmp_path / "inventory.db"))
    checked = bundle.verify(manifest)
    env = bundle._probe_environment(checked)
    assert not set(installed).intersection(env)
    assert not set(bundle.FIELD_ENV.values()).intersection(env)
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    assert env["IRS_XML_INVENTORY_PATH"] == str(tmp_path / "inventory.db")
    assert all(env[name] == checked[key]["path"] for key, name in bundle.ENV.items())
    with pytest.raises(ValueError, match="Incomplete release"):
        bundle._probe_environment({**checked, "grant_review": {"path": "unpaired"}})


def test_clean_offline_user_with_reviewed_grants(staged, tmp_path):
    main, review = staged
    paths = {k: tmp_path / (k + ".db") for k in bundle.ENV | bundle.FIELD_ENV}
    paths.update(main=main, grant_review=review)
    before = [bundle.digest(p) for p in staged]
    env = bundle._probe_environment({k: {"path": str(p)} for k, p in paths.items()})
    script = """
import csv, io, sys
sys.modules['usermgr_client'] = None
def offline(event, args):
    if event in ('socket.connect', 'socket.bind'):
        raise AssertionError('unexpected network activity')
sys.addaudithook(offline)

import app, release_bundle
from access.probe import isolated_application
from queries import ngo_grants_out

with isolated_application(app.create_app) as site, site.test_client() as client:
    release_bundle.verify_probe_access(app.app, client)
    form = dict(qkey='ngo_grants_out', ein_list='110000001', use_resolved_grants='on')
    page = client.post('/query/ngo_grants_out', data=form)
    assert page.status_code == 200 and '220000002' in page.text
    export = client.post('/export', data=form)
    assert export.status_code == 200
    rows = csv.DictReader(io.StringIO(export.text))
    assert rows.fieldnames == ngo_grants_out.headers_for_form(form)
    assert {r['grant_id']: r['recipient_ein'] for r in rows} == {
        '1': '220000002', '2': '', '3': '220000002', '4': '220000002'}
"""
    subprocess.run([sys.executable, "-B", "-c", script], env=env,
                   cwd=Path(bundle.__file__).parent, timeout=60, check=True)
    assert [bundle.digest(p) for p in staged] == before
