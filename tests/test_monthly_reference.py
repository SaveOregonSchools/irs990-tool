import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import check_reference_updates as check
import monthly_reference as reference
import pytest
from release_bundle import load, write


class Body(io.BytesIO):
    status = 200

    def __init__(self, data, url, headers):
        super().__init__(data)
        self.url, self.headers = url, headers

    def geturl(self):
        return self.url


def test_bmf_download_is_pinned_as_a_group_and_reused_in_later_runs(tmp_path):
    base = tmp_path / "old"
    base.mkdir()
    rows, files, remote = [], [], {}
    date = "Mon, 07 Dec 2026 05:11:02 GMT"
    for i, n in enumerate(sorted(check.BMF_FILES), 1):
        url = "https://www.irs.gov/pub/irs-soi/" + n
        data = f"EIN,NAME\n00000000{i},Filer\n".encode()
        (base / n).write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        files.append(dict(name=n, header=["EIN", "NAME"], sha256=sha))
        rows.append(
            dict(asset=n, source_url=url, status="changed" if i == 1 else "unchanged", last_modified=date)
        )
        remote[url] = data.replace(b"Filer", b"Revised") if i == 1 else data
    write(base / "manifest.json", dict(files=files, source="IRS"))
    counts = []

    def get(request, timeout):
        counts.append(request.get_method())
        data = remote[request.full_url]
        return Body(data, request.full_url, {"Last-Modified": date, "Content-Length": str(len(data))})

    opener = SimpleNamespace(open=get)
    dest = reference.bmf_snapshot(rows, base, tmp_path / "cache", opener)
    assert (
        counts.count("GET") == 1
        and counts.count("HEAD") == 4
        and load(dest / "manifest.json")["records"] == 4
    )
    counts.clear()
    assert reference.bmf_snapshot(rows, base, tmp_path / "cache", opener) == dest and counts == []
    (dest / "eo1.csv").write_bytes(b"altered")
    with pytest.raises(ValueError, match="cache mismatch"):
        reference.bmf_snapshot(rows, base, tmp_path / "cache", opener)


def test_bmf_mixed_provider_revisions_leave_no_completed_manifest(tmp_path):
    base = tmp_path / "old"
    base.mkdir()
    date = "Mon, 07 Dec 2026 05:11:02 GMT"
    rows = []
    files = []
    for name in sorted(check.BMF_FILES):
        data = b"EIN,NAME\n111111111,Filer\n"
        (base / name).write_bytes(data)
        files.append(dict(name=name, header=["EIN", "NAME"], sha256=hashlib.sha256(data).hexdigest()))
        rows.append(
            dict(
                asset=name,
                source_url="https://www.irs.gov/pub/irs-soi/" + name,
                status="unchanged",
                last_modified=date,
            )
        )
    write(base / "manifest.json", dict(files=files, source="IRS"))

    def get(request, timeout):
        return Body(
            b"",
            request.full_url,
            {"Last-Modified": "different" if request.full_url.endswith("eo4.csv") else date},
        )

    with pytest.raises(ValueError, match="group changed"):
        reference.bmf_snapshot(rows, base, tmp_path / "cache", SimpleNamespace(open=get))
    assert not list((tmp_path / "cache").rglob("manifest.json"))


@pytest.mark.parametrize(
    "body,reuse",
    [
        (b"2|beta\n1|alpha\n1|alpha\n", True),
        (b"2|beta\n1|alpha\n", False),
        (b"2|gamma\n1|alpha\n1|alpha\n", False),
    ],
)
def test_dol_reordering_preserves_source_lines_only_for_identical_records(tmp_path, body, reuse):
    year = "2020"
    root = tmp_path / "prior"
    folder = root / year
    folder.mkdir(parents=True)
    name = f"lm_data_data_{year}.txt"
    header = b"RPT_ID|NAME\n"
    prior = header + b"1|alpha\n1|alpha\n2|beta\n"
    files = {"lm_data_meta.txt": b"RPT_ID NOT NULL INTEGER\nNAME NOT NULL VARCHAR\n", name: prior}
    for n, content in files.items():
        (folder / n).write_bytes(content)
    hashes = {n: hashlib.sha256(content).hexdigest() for n, content in files.items()}
    write(root / "2020.json", dict(members=hashes))
    files[name] = header + body
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for n, content in files.items():
            z.writestr(n, content)
    archive = buffer.getvalue()
    listing = json.dumps(dict(filenames=[year], encriptedFilenames=["tok"])).encode()
    replies = iter([b"", listing, archive])

    def get(request, timeout):
        payload = next(replies)
        return Body(payload, check.OLMS, {"Content-Length": str(len(payload))})

    rows = [dict(asset=year, status="changed", provider_bytes=len(archive))]
    inputs, receipts, changed = reference.olms_years(
        rows, dict(olms_inputs=root, olms_receipts=root), tmp_path / "next", SimpleNamespace(open=get)
    )
    receipt = load(receipts / "2020.json")
    assert changed == ([] if reuse else [year])
    assert (inputs / year / name).read_bytes() == (prior if reuse else header + body)
    observed = hashlib.sha256(header + body).hexdigest()
    assert receipt["equivalent_provider_members"] == ({name: observed} if reuse else {})
    assert receipt["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    check.olms_archive(
        year, tmp_path / "unused.zip", receipts, hashes if reuse else {**hashes, name: observed}
    )


def test_dol_reordering_checks_whole_multiline_records(tmp_path):
    source = tmp_path / "lm_data_data_2010.txt"
    (tmp_path / "lm_data_meta.txt").write_bytes(b"NAME NOT NULL VARCHAR\nRPT_ID NOT NULL INTEGER\n")
    source.write_bytes(b"NAME|RPT_ID\nfirst\nline|1\nsecond\npart|2\n")
    assert reference.same_olms_filings(source, b"NAME|RPT_ID\nsecond\npart|2\nfirst\nline|1\n")
    assert not reference.same_olms_filings(source, b"NAME|RPT_ID\nsecond\nline|1\nfirst\npart|2\n")
