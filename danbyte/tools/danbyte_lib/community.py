"""``community/`` in the catalog: every upstream device and module type that has
no Danbyte version, for Danbyte's library browser.

Written by ``danbyte-lib build-catalog`` beside the other catalog files::

    community.json                     one compact row per type (#/$defs/community)
    community/device-types/<Maker>/…   the upstream YAML, byte for byte
    community/module-types/<Maker>/…
    community/all.zip                  the same files and index in one download
    community/makers/<maker>.zip       one maker's, the same way

Danbyte lists ``community.json`` after the types with a 3D model and fetches
one YAML when a person adds that type. The zips are for an install with no
internet at all: a person carries one over and uploads it.

A type the library has its own version of (in a pack, with the same maker and
the same part number, slug or upstream file) is left out, so nothing is listed
twice. What the YAML does not say is left empty: no category is guessed.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import zipfile
from pathlib import Path

import yaml

from .repo import YAML_EXT, Repo, slugify

FOLDER = "community"
INDEX = "community.json"
KINDS = {"device": "device-types", "module": "module-types"}
#: A row's columns, in order (#/$defs/community, ``fields``).
FIELDS = ["kind", "file", "model", "part_number", "slug", "u_height", "ports", "bays", "hash"]
#: Hex digits of the YAML's SHA-256 a row keeps: enough to tell a changed
#: file, and little of what doesn't compress.
HASH_LEN = 8
#: Interfaces that are no socket on the box.
_NO_PORT = {"virtual", "lag", "bridge"}
#: Every zip member's time, so a zip changes only when its files do.
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _key(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _count(doc: dict, *sections: str) -> int:
    return sum(1 for s in sections for r in (doc.get(s) if isinstance(doc.get(s), list) else [])
               if isinstance(r, dict) and r.get("type") not in _NO_PORT)


def _text(v) -> str:
    return " ".join(str(v).split()) if isinstance(v, (str, int, float)) else ""


def _height(doc: dict):
    v = doc.get("u_height")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v) if v == int(v) else v


class Taken:
    """What the library's own entries already cover."""

    def __init__(self, rows: list[dict]):
        self.files: set[str] = set()
        self.names: set[tuple] = set()
        for r in rows:
            # Danbyte lists an entry by its pack; one in no pack is not
            # offered there, so its community version stays.
            if r["kind"] not in KINDS or not r.get("packs"):
                continue
            if r.get("upstream"):
                self.files.add(r["upstream"])
            maker = _key(r["vendor"])
            for what in ("part_number", "slug"):
                if r.get(what):
                    self.names.add((r["kind"], maker, what, _key(r[what])))

    def has(self, kind: str, rel: str, maker: str, part: str, slug: str) -> bool:
        return (rel in self.files
                or bool(part) and (kind, _key(maker), "part_number", _key(part)) in self.names
                or bool(slug) and (kind, _key(maker), "slug", _key(slug)) in self.names)


def collect(repo: Repo, rows: list[dict]) -> tuple[dict[str, list], list[str]]:
    """``{maker: [(row, repository path)]}`` and the problems."""
    taken, problems = Taken(rows), []
    makers: dict[str, list] = {}
    for kind, folder in KINDS.items():
        for path in sorted((repo.root / folder).glob("*/*")):
            if path.suffix not in YAML_EXT or not path.is_file():
                continue
            rel = path.relative_to(repo.root).as_posix()
            raw = path.read_bytes()
            try:
                doc = yaml.load(raw, Loader=_Loader)
            except (yaml.YAMLError, UnicodeDecodeError) as exc:
                problems.append(f"{rel}: not valid YAML ({str(exc).splitlines()[0]}) - skipped")
                continue
            maker = _text(doc.get("manufacturer")) if isinstance(doc, dict) else ""
            model = _text(doc.get("model")) if isinstance(doc, dict) else ""
            if not maker or not model:
                problems.append(f"{rel}: no manufacturer or model - skipped")
                continue
            part, slug = _text(doc.get("part_number")), _text(doc.get("slug"))
            if taken.has(kind, rel, maker, part, slug):
                continue
            row = [kind, rel, model, part, slug, _height(doc) if kind == "device" else None,
                   _count(doc, "interfaces", "front-ports"),
                   _count(doc, "module-bays", "device-bays"),
                   hashlib.sha256(raw).hexdigest()[:HASH_LEN]]
            makers.setdefault(maker, []).append(row)
    for rows_ in makers.values():
        rows_.sort(key=lambda r: (r[0], r[2].casefold(), r[1]))
    return dict(sorted(makers.items(), key=lambda kv: (kv[0].casefold(), kv[0]))), problems


def index_text(fmt: str, generated: str, makers: dict[str, list]) -> str:
    """The index as JSON, one type per line: small, and readable in a diff."""
    head = {"format": fmt, "generated": generated,
            "count": sum(len(v) for v in makers.values()), "root": f"{FOLDER}/", "fields": FIELDS}
    out = json.dumps(head, ensure_ascii=False)[:-1] + ',"makers":{'
    blocks = []
    for maker, rows in makers.items():
        lines = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows)
        blocks.append(f"\n{json.dumps(maker, ensure_ascii=False)}:[\n{lines}]")
    return out + ",".join(blocks) + "\n}}\n"


def _zip(path: Path, repo: Repo, fmt: str, generated: str, makers: dict[str, list]) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        def put(name: str, data: bytes):
            info = zipfile.ZipInfo(name, _ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            z.writestr(info, data)

        put(INDEX, index_text(fmt, generated, makers).encode("utf-8"))
        for rel in sorted(r[1] for rows in makers.values() for r in rows):
            put(f"{FOLDER}/{rel}", (repo.root / rel).read_bytes())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())


def build(repo: Repo, out: Path, rows: list[dict], *, fmt: str, generated: str,
          copy_files: bool = True, zips: bool = True) -> dict:
    """Write the index, the YAML files and the zips into ``out``. ``rows``:
    the catalog's own. Returns ``{count, problems}``."""
    makers, problems = collect(repo, rows)
    (out / INDEX).write_text(index_text(fmt, generated, makers), encoding="utf-8")
    base = out / FOLDER
    if base.is_dir():  # a type that has a Danbyte version by now must go
        shutil.rmtree(base)
    if copy_files:
        for rows_ in makers.values():
            for r in rows_:
                dst = base / r[1]
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repo.root / r[1], dst)
    if zips:
        _zip(base / "all.zip", repo, fmt, generated, makers)
        by_slug: dict[str, dict] = {}
        for maker, rows_ in makers.items():  # "Foo" and "FOO" share a file
            by_slug.setdefault(slugify(maker), {})[maker] = rows_
        for slug, part in by_slug.items():
            _zip(base / "makers" / f"{slug}.zip", repo, fmt, generated, part)
    return {"count": sum(len(v) for v in makers.values()), "problems": problems}


_SAFE = re.compile(r"^(device|module)-types/[^/]+/[^/]+\.ya?ml$")


def check(out: Path, *, files: bool) -> list[str]:
    """What the schema can't say: every row's file is there and unchanged."""
    doc = json.loads((out / INDEX).read_text(encoding="utf-8"))
    problems, seen, n = [], set(), 0
    for rows in doc["makers"].values():
        for r in rows:
            n += 1
            rel = r[1]
            if not _SAFE.match(rel) or rel in seen:
                problems.append(f"{INDEX}: {rel}: not a type's path, or twice")
                continue
            seen.add(rel)
            path = out / FOLDER / rel
            if files and (not path.is_file()
                          or hashlib.sha256(path.read_bytes()).hexdigest()[:HASH_LEN] != r[8]):
                problems.append(f"{FOLDER}/{rel}: missing or not what the index says")
    if n != doc["count"]:
        problems.append(f"{INDEX}: count is {doc['count']}, holds {n}")
    return problems
