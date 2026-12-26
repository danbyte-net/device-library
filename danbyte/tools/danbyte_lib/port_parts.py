"""Port parts: one small model per kind of port (an RJ45 jack, an SFP cage,
an LC adapter) that Danbyte's generated models place at every port of the
types a part lists (Danbyte docs: dcim/model-packs.md, Port parts).

A model pack carries them in ``port-parts/``::

    port-parts/index.yaml        version: 1, parts: [{name, file, ...}]
    port-parts/rj45.glb

The library keeps one set, in ``danbyte/port-parts/`` with the same index
(``file:`` is ``port-parts/<name>.glb``, relative to ``danbyte/`` here and to
the pack's root in a pack). ``split-pack`` updates it by name from a pack;
a pack names the parts it ships in ``port_parts:`` and ``build-pack`` writes
them with their index. Danbyte matches parts by name per tenant, so one
installed pack that carries them is enough: the ``port-parts`` pack, which
the switch and panel packs require.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from . import glb as g
from . import merge as m
from . import yamlio

FOLDER = "port-parts"
INDEX = "port-parts/index.yaml"
SCHEMA = "port-parts.schema.json"
INDEX_VERSION = 1
HEADER = ("Port parts: one model per kind of port, placed by Danbyte's generated models at every "
          "port of the types a part lists. Updated by `danbyte-lib split-pack` from a pack's "
          "port-parts/; the pack that ships them names them in port_parts:.")
#: The order a part's fields are written in.
FIELDS = ("name", "file", "opening_mm", "depth_mm", "pitch_mm", "seat_mm", "outline_mm",
          "leds", "port_types", "comments", "sha256")


class PortPartError(ValueError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ordered(part: dict) -> dict:
    out = {k: part[k] for k in FIELDS if k in part}
    out.update({k: v for k, v in part.items() if k not in out})
    return out


def index_path(danbyte_dir: Path) -> Path:
    return Path(danbyte_dir) / INDEX


def load_index(path: Path) -> dict:
    """An index file as ``{version, parts}``; ``{}`` when there is none."""
    path = Path(path)
    if not path.is_file():
        return {}
    doc = m.load_file(path)
    if not isinstance(doc, dict):
        raise PortPartError(f"{path.name}: not a mapping")
    return doc


def parts_of(doc: dict) -> list[dict]:
    parts = doc.get("parts") if isinstance(doc, dict) else None
    return [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []


def dump_index(parts: list[dict], *, schema_ref: str | None = None) -> str:
    """The library's ``index.yaml`` text (with ``schema_ref`` its editor line
    and header), or a pack's (without)."""
    body = yamlio.dump({"version": INDEX_VERSION, "parts": [_ordered(p) for p in parts]})
    if schema_ref is None:
        return body
    return yamlio.SCHEMA_LINE.format(rel=schema_ref) + f"\n# {HEADER}\n" + body


def problems(doc: dict, base: Path) -> tuple[list[str], list[str]]:
    """What the schema can't say of an index: ``(errors, warnings)``. Names
    unique, each file there under ``port-parts/`` with the index's sha256 and
    through the glb checks, a port type claimed once, the pitch no smaller
    than the opening, no stray model. ``base`` is the folder ``file:`` is
    relative to (``danbyte/``, or a pack's root)."""
    errors: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()
    files: dict[str, str] = {}
    claimed: dict[str, str] = {}
    for p in parts_of(doc):
        name = str(p.get("name") or "")
        if name in seen:
            errors.append(f"{name}: named twice")
            continue
        seen.add(name)
        rel = str(p.get("file") or "")
        if rel in files:
            warnings.append(f"{name}: {rel} is also {files[rel]}'s file")
        files.setdefault(rel, name)
        path = base / rel
        if not rel.startswith(FOLDER + "/") or not path.is_file():
            errors.append(f"{name}: {rel} is missing")
        else:
            got = g.sha256(path)
            if got != str(p.get("sha256") or "").lower():
                errors.append(f"{name}: sha256 in the index is {str(p.get('sha256'))[:12]}…; "
                              f"{rel} is {got[:12]}…")
            rep = g.check(path, "port-part")
            errors += [f"{name} ({path.name}): {x}" for x in rep.problems]
            warnings += [f"{name} ({path.name}): {x}" for x in rep.warnings]
        for t in p.get("port_types") or []:
            if t in claimed:
                warnings.append(f"{name}: port type {t} is also {claimed[t]}'s; "
                                f"Danbyte gives such ports {min(name, claimed[t])}")
            else:
                claimed[str(t)] = name
        if len(p.get("outline_mm") or []) % 2:
            errors.append(f"{name}: outline_mm needs an x and a y for every corner")
        op, pitch = p.get("opening_mm"), p.get("pitch_mm")
        if isinstance(op, list) and isinstance(pitch, list) and len(op) == len(pitch) == 2:
            for axis, a, b in (("x", pitch[0], op[0]), ("y", pitch[1], op[1])):
                if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a < b - 0.05:
                    warnings.append(f"{name}: pitch_mm {axis} {a} is smaller than the opening {b}")
    folder = base / FOLDER
    if folder.is_dir():
        named = set(files)
        for f in sorted(folder.glob("*.glb")):
            if f"{FOLDER}/{f.name}" not in named:
                warnings.append(f"{FOLDER}/{f.name}: no part names it")
    return errors, warnings


def merge_parts(current: list[dict], incoming: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """``current`` updated by name from ``incoming``: a part already there is
    replaced in place, a new one is added at the end. Answers the parts and
    the names ``(added, updated)``."""
    out = [dict(p) for p in current]
    where = {str(p.get("name")): i for i, p in enumerate(out)}
    added, updated = [], []
    for p in incoming:
        name = str(p.get("name"))
        if name in where:
            if out[where[name]] != p:
                updated.append(name)
            out[where[name]] = dict(p)
        else:
            where[name] = len(out)
            out.append(dict(p))
            added.append(name)
    return out, added, updated


def select(danbyte_dir: Path, names: list[str]) -> tuple[list[dict], dict[str, bytes], list[str]]:
    """The parts a pack ships, by name, in the order it lists them: their
    index entries (``sha256`` the file's), their files by pack path, and
    the problems (a name not in the index, a file missing or not the
    index's)."""
    doc = load_index(index_path(danbyte_dir))
    by_name = {str(p.get("name")): p for p in parts_of(doc)}
    parts: list[dict] = []
    files: dict[str, bytes] = {}
    errors: list[str] = []
    for name in names:
        p = by_name.get(str(name))
        if p is None:
            errors.append(f"port_parts: {name} is not in danbyte/{INDEX}")
            continue
        rel = str(p.get("file") or "")
        path = Path(danbyte_dir) / rel
        if not rel.startswith(FOLDER + "/") or not path.is_file():
            errors.append(f"port part {name}: {rel} is not in danbyte/{FOLDER}/")
            continue
        blob = path.read_bytes()
        got = sha256(blob)
        if str(p.get("sha256") or "").lower() != got:
            errors.append(f"port part {name}: sha256 in danbyte/{INDEX} is not {rel}'s ({got})")
            continue
        parts.append({**p, "sha256": got})
        files[rel] = blob
    return parts, files, errors
