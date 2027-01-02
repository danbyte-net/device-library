"""Cables: schema, checks, the pack file, the catalog row."""
import datetime as dt

from danbyte_lib import build_pack, catalog, glb, schemas
from danbyte_lib import merge as m
from danbyte_lib.repo import Repo
from danbyte_lib.split_pack import split_pack
from danbyte_lib.validate import Validator

from helpers import glb_bytes, good_glb, tmp_repo, write

CABLE = """manufacturer: Acme
name: EX-6A
medium: cat6a
outer_diameter_mm: 5.84
wiring: t568b
plug: {a: EX-PLUG}
parts:
- {part_number: EX-10, length: 10, length_unit: ft, color: "#FFFFFF", color_name: White}
- {part_number: EX-1, length: 1, color: "#ffffff"}
- {part_number: EX-2, length: 1, color: "#2563eb"}
meta: {category: cable}
"""
PLUG = """name: EX-PLUG
kind: plug
connector: rj45
fits: [1000base-t]
model3d: {file: assets/Acme/EX-PLUG.glb, renders: {iso: assets/Acme/EX-PLUG.iso.webp}}
meta: {category: pluggable}
"""
PACK = """id: acme
name: Acme
version: 0.1.0
license: CC0-1.0
min_danbyte: 0.24.0
types: {cable: [Acme/EX-6A], pluggable: [Acme/EX-PLUG]}
"""


def _repo(tmp_path, cable=CABLE) -> Repo:
    root = tmp_repo(tmp_path)
    write(root / "danbyte/cables/Acme/EX-6A.yaml", cable)
    write(root / "danbyte/pluggables/Acme/EX-PLUG.yaml", PLUG)
    write(root / "danbyte/packs/acme/pack.yaml", PACK)
    (root / "danbyte/assets/Acme").mkdir(parents=True, exist_ok=True)
    (root / "danbyte/assets/Acme/EX-PLUG.glb").write_bytes(glb_bytes(good_glb()))
    (root / "danbyte/assets/Acme/EX-PLUG.iso.webp").write_bytes(b"webp")
    return Repo(root)


def _errors(tmp_path, cable=CABLE):
    repo = _repo(tmp_path, cable)
    [r] = Validator(repo).run([str(repo.danbyte / "cables/Acme/EX-6A.yaml")])
    return r.errors


def test_the_checks(tmp_path):
    assert _errors(tmp_path / "ok") == []
    for i, (old, new, why) in enumerate((
            ("medium: cat6a", "medium: rope", "medium"), ("a: EX-PLUG", "a: NONE", "no pluggable Acme/NONE"),
            ("EX-2", "ex-1", "twice"), ("wiring: t568b", "fiber_count: 2", "no fibres"),
            ("wiring: t568b", "count: 2", "ribbon"), ("#2563eb", "blue", "blue"))):
        assert any(why in e for e in _errors(tmp_path / str(i), CABLE.replace(old, new))), why


def test_the_catalog_row(tmp_path):
    repo = _repo(tmp_path)
    [e] = repo.entries(("cable",))
    row, record = catalog.row_of(repo, e, {}, dt.date(2027, 1, 2))
    assert (row["id"], row["category"], row["model"]) == ("cable/Acme/EX-6A", "cable", "EX-6A")
    assert row["thumbnail"] == "assets/Acme/EX-PLUG.iso.webp" and row["has_3d"]
    assert row["cable"] == {
        "medium": "cat6a", "outer_diameter_mm": 5.84, "min_bend_mm": None, "fiber_count": None,
        "wiring": {"a": "t568b", "b": "t568b"},
        "plugs": {"a": "pluggable/Acme/EX-PLUG", "b": None},
        "part_count": 3, "lengths": ["1 m", "10 ft"],
        "colors": [{"color": "#ffffff", "name": "White"}, {"color": "#2563eb", "name": None}]}
    assert len(record["parts"]) == 3
    v = schemas.validator(repo.danbyte / "schema", "catalog.schema.json", "/$defs/row")
    assert not schemas.messages(v, row)


def test_the_pack_and_back(tmp_path):
    repo = _repo(tmp_path / "a")
    files, facts = build_pack.pack_files(repo, "acme")
    assert facts["counts"] == {"cable": 1, "pluggable": 1}
    folder = tmp_path / "pack"
    for rel, blob in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(blob)
    assert m.load_file(folder / "pack.yaml")["types"] == {"cable": ["EX-6A"], "accessory": ["EX-PLUG"]}
    other = Repo(tmp_repo(tmp_path / "b"))
    report = split_pack(other, folder)
    assert not report.problems and not [n for n in report.notes if "cable" in n], report
    got = other.find("cable/Acme/EX-6A").data
    assert {k: v for k, v in got.items() if k != "format"} == m.load_file(repo.danbyte / "cables/Acme/EX-6A.yaml")


def test_a_plugs_small_copy_needs_no_ao(tmp_path):
    doc = good_glb()
    for mat in doc["materials"]:
        mat.pop("occlusionTexture", None)
    path = tmp_path / "EX-PLUG.far.glb"
    path.write_bytes(glb_bytes(doc))
    assert any("AO" in p for p in glb.check(path).problems)
    assert not any("AO" in p for p in glb.check(path, needs_ao=False).problems)
