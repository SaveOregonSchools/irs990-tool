"""Acquire a pinned FAC CSV, reusing a verified local prefix when its full publisher digest agrees."""

import hashlib
import os
import re
import uuid
from contextlib import closing
from pathlib import Path
from urllib.request import HTTPSHandler, Request, build_opener

import fac_bulk

PART = 8 * 1024 * 1024
TAIL = 1024 * 1024


def _write_checked(path, streams):
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    blocks = []
    buffered = bytearray()
    with path.open("xb") as output:
        for stream, limit in streams:
            remaining = limit
            while remaining:
                chunk = stream.read(min(remaining, PART))
                if not chunk:
                    raise ValueError("Incomplete FAC CSV transfer")
                remaining -= len(chunk)
                output.write(chunk)
                sha.update(chunk)
                md5.update(chunk)
                buffered.extend(chunk)
                if len(buffered) >= PART:
                    blocks.append(hashlib.md5(buffered[:PART], usedforsecurity=False).digest())
                    del buffered[:PART]
        if buffered:
            blocks.append(hashlib.md5(buffered, usedforsecurity=False).digest())
    multi = hashlib.md5(b"".join(blocks), usedforsecurity=False).hexdigest() + "-" + str(len(blocks))
    return sha.hexdigest(), {md5.hexdigest(), multi}


def acquire(asset, directory, *, opener=None):
    url = asset["source_url"]
    if url not in fac_bulk.CURRENT_DOWNLOAD_URLS or asset["asset"] != url.rsplit("/", 1)[1]:
        raise ValueError("Unknown FAC bulk asset")
    old = Path(asset["local_file"]).resolve(strict=True) if asset.get("local_file") else None
    if old is not None:
        with old.open("rb") as source:
            old_sha = hashlib.file_digest(source, "sha256").hexdigest()
        if old_sha != asset["installed_sha256"]:
            raise ValueError("Cached FAC input differs from the installed source receipt")
        if asset["status"] == "unchanged":
            return dict(
                file=str(old),
                sha256=old_sha,
                bytes=old.stat().st_size,
                transfer_bytes=0,
                reused_bytes=old.stat().st_size,
            )
    size = asset["provider_bytes"]
    tag = (asset["etag"] or "").strip('"')
    if not isinstance(size, int) or size <= 0 or not re.fullmatch(r"[0-9a-f]{32}(?:-[1-9][0-9]*)?", tag):
        raise ValueError("FAC revision lacks a verifiable size and publisher digest")
    folder = Path(directory) / tag
    folder.mkdir(exist_ok=True, parents=True)
    output = folder / asset["asset"]
    temp = folder / (output.name + "." + uuid.uuid4().hex + ".part")
    receipt = dict(
        provider_etag=tag, provider_last_modified=asset.get("last_modified"), source_url=url, bytes=size
    )
    if opener is None:
        opener = build_opener(
            fac_bulk._AllowlistedFacRedirectHandler(),
            HTTPSHandler(context=fac_bulk.fac_download_ssl_context()),
        )

    def fetch(span=None):
        headers = {"If-Match": '"' + tag + '"', "Accept-Encoding": "identity"}
        if span:
            headers["Range"] = span
        response = opener.open(Request(url, headers=headers), timeout=90)
        if (
            response.headers.get("ETag", "").strip('"') != tag
            or response.headers.get("Content-Encoding", "identity") != "identity"
        ):
            response.close()
            raise ValueError("FAC changed the selected revision")
        return response

    transferred = 0
    try:
        if output.exists():
            # Check the provider digest before trusting an earlier local acquisition.
            with output.open("rb") as src:
                sha, tags = _hash_existing(src)
            if output.stat().st_size != size or tag not in tags:
                raise ValueError("Existing FAC revision disagrees with the publisher")
            return dict(receipt, file=str(output), sha256=sha, transfer_bytes=0, reused_bytes=size)
        prefix = max(0, min(old.stat().st_size, size) - TAIL) if old else 0
        if old and prefix and abs(size - old.stat().st_size) < 4 * TAIL:
            with closing(fetch(f"bytes={prefix}-{size - 1}")) as remote, old.open("rb") as local:
                if (
                    remote.status == 206
                    and remote.headers.get("Content-Range") == f"bytes {prefix}-{size - 1}/{size}"
                ):
                    sha, tags = _write_checked(temp, [(local, prefix), (remote, size - prefix)])
                    transferred += size - prefix
                    if tag in tags:
                        os.replace(temp, output)
                        return dict(
                            receipt,
                            file=str(output),
                            sha256=sha,
                            transfer_bytes=transferred,
                            reused_bytes=prefix,
                        )
                    temp.unlink()
        with closing(fetch()) as remote:
            if remote.status != 200:
                raise ValueError("FAC did not return the full pinned CSV")
            sha, tags = _write_checked(temp, [(remote, size)])
            if remote.read(1) or tag not in tags:
                raise ValueError("Reconstructed FAC CSV does not match its publisher digest")
        os.replace(temp, output)
        return dict(receipt, file=str(output), sha256=sha, transfer_bytes=transferred + size, reused_bytes=0)
    finally:
        temp.unlink(missing_ok=True)


def _hash_existing(stream):
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    parts = []
    for block in iter(lambda: stream.read(PART), b""):
        sha.update(block)
        md5.update(block)
        parts.append(hashlib.md5(block, usedforsecurity=False).digest())
    combined = hashlib.md5(b"".join(parts), usedforsecurity=False).hexdigest() + "-" + str(len(parts))
    return sha.hexdigest(), {md5.hexdigest(), combined}
