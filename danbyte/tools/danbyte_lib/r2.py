"""Copy the built catalog to the R2 bucket behind library.danbyte.net.

Only what differs is copied, by checksum: files first, the lists that name them
last, so that nobody gets a list with a file that isn't there. A file that the
catalog no longer has stays for KEEP_DAYS, for those who still have the old list.

    python -m danbyte_lib.r2 site-data

R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET come from the
environment. The standard library is enough, so that the job installs nothing.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import http.client
import json
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

#: In this order, after everything else.
LISTS = ("community.json", "vendors.json", "catalog.json", "packs.json")
#: When each file went out of the catalog.
GONE = "_gone.json"
KEEP_DAYS = 30
TYPES = {
    "glb": "model/gltf-binary", "json": "application/json", "yaml": "application/yaml",
    "yml": "application/yaml", "zip": "application/zip", "webp": "image/webp",
    "png": "image/png", "jpg": "image/jpeg",
}
TRIES = 5


def headers(key: str) -> dict[str, str]:
    """What a browser and Cloudflare are told about a file. The name of a pack
    has its version, so it never changes; other names stay the same."""
    kind = key.rsplit(".", 1)[-1].lower()
    out = {"Content-Type": TYPES.get(kind, "application/octet-stream")}
    if key.startswith("packs/") and kind == "zip":
        out["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        out["Cache-Control"] = f"public, max-age={300 if '/' not in key else 3600}"
    if kind == "zip":
        out["Content-Disposition"] = "attachment"
    return out


class Bucket:
    """The few S3 calls that are needed, signed with AWS signature version 4."""

    def __init__(self, account: str, key_id: str, secret: str, name: str):
        self.host = f"{account}.r2.cloudflarestorage.com"
        self.key_id, self.secret, self.name = key_id, secret, name
        self._local = threading.local()

    def _signed(self, method: str, path: str, query: str, body: bytes) -> dict[str, str]:
        now = datetime.datetime.now(datetime.UTC)
        day, stamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
        digest = hashlib.sha256(body).hexdigest()
        out = {"host": self.host, "x-amz-content-sha256": digest, "x-amz-date": stamp}
        names = ";".join(sorted(out))
        request = "\n".join([method, path, query, *(f"{k}:{out[k]}" for k in sorted(out)),
                             "", names, digest])
        scope = f"{day}/auto/s3/aws4_request"
        text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope,
                          hashlib.sha256(request.encode()).hexdigest()])
        key = b"AWS4" + self.secret.encode()
        for part in (*scope.split("/"), text):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        out["authorization"] = (f"AWS4-HMAC-SHA256 Credential={self.key_id}/{scope}, "
                                f"SignedHeaders={names}, Signature={key.hex()}")
        return out

    def call(self, method: str, key: str = "", query: str = "", body: bytes = b"",
             extra: dict[str, str] | None = None) -> bytes:
        path = f"/{self.name}" + (f"/{quote(key)}" if key else "")
        why = ""
        for turn in range(TRIES):
            if turn:
                time.sleep(2 ** turn)
            try:
                conn = getattr(self._local, "conn", None)
                if conn is None:
                    conn = self._local.conn = http.client.HTTPSConnection(self.host, timeout=180)
                conn.request(method, path + (f"?{query}" if query else ""), body=body or None,
                             headers={**(extra or {}), **self._signed(method, path, query, body)})
                answer = conn.getresponse()
                data = answer.read()
            except (OSError, http.client.HTTPException) as exc:
                self._local.conn, why = None, type(exc).__name__
                continue
            if answer.status < 300:
                return data
            why = f"{answer.status} {data[:200].decode(errors='replace')}"
            if answer.status < 500 and answer.status != 429:
                break
        raise SystemExit(f"{method} {key or 'list'}: {why}")

    def files(self) -> dict[str, str]:
        """``{name: MD5}``."""
        out: dict[str, str] = {}
        token = ""
        while True:
            query = "&".join([*([f"continuation-token={quote(token, safe='')}"] if token else []),
                              "list-type=2", "max-keys=1000"])
            root = ET.fromstring(self.call("GET", query=query))
            ns = {"s": root.tag[1:].split("}")[0]}
            for row in root.findall("s:Contents", ns):
                out[row.findtext("s:Key", "", ns)] = row.findtext("s:ETag", "", ns).strip('"')
            token = root.findtext("s:NextContinuationToken", "", ns)
            if not token:
                return out

    def read(self, key: str) -> bytes:
        return self.call("GET", key)

    def put(self, key: str, body: bytes) -> None:
        self.call("PUT", key, body=body, extra=headers(key))

    def delete(self, key: str) -> None:
        self.call("DELETE", key)


def md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()


def sync(site: Path, bucket, today: datetime.date) -> None:
    local = {p.relative_to(site).as_posix(): p for p in site.rglob("*") if p.is_file()}
    missing = [n for n in LISTS if n not in local]
    if missing:
        raise SystemExit(f"{site} is not a whole catalog: no {', '.join(missing)}.")
    want = {k: md5(p) for k, p in local.items()}
    have = bucket.files()
    todo = [k for k in local if have.get(k) != want[k]]
    print(f"{len(local)} files, {len(todo)} to copy")
    with ThreadPoolExecutor(24) as pool:
        list(pool.map(lambda k: bucket.put(k, local[k].read_bytes()),
                      [k for k in todo if k not in LISTS]))
    for name in LISTS:
        if name in todo:
            bucket.put(name, local[name].read_bytes())

    known = json.loads(bucket.read(GONE)) if GONE in have else {}
    gone = {k: known.get(k, today.isoformat()) for k in sorted(have) if k not in local and k != GONE}
    limit = (today - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    old = [k for k, since in gone.items() if since <= limit]
    for key in old:
        bucket.delete(key)
        del gone[key]
    if gone != known:
        bucket.put(GONE, json.dumps(gone, indent=1).encode())
    print(f"{len(gone)} no longer in the catalog, {len(old)} deleted")

    have = bucket.files()
    wrong = [k for k in want if have.get(k) != want[k]]
    if wrong:
        raise SystemExit(f"{len(wrong)} files are not the same, such as {wrong[0]}.")
    print("Every file is the same.")


def main() -> None:
    names = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    values = [os.environ.get(n, "").strip() for n in names]
    if not all(values) or len(sys.argv) != 2:
        raise SystemExit(f"Usage: python -m danbyte_lib.r2 <folder>, with {', '.join(names)}.")
    sync(Path(sys.argv[1]), Bucket(*values), datetime.datetime.now(datetime.UTC).date())


if __name__ == "__main__":
    main()
