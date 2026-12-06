"""Port parts: the index schema, split-pack copying them into the library,
build-pack shipping them in the port-parts pack, and the packs that need it."""
import datetime as dt
import hashlib
import io
import json
import zipfile

import pytest

from danbyte_lib import build_pack, catalog, schemas
from danbyte_lib import merge as m
from danbyte_lib import port_parts as pp
from danbyte_lib.repo import Repo
from danbyte_lib.split_pack import split_pack
from danbyte_lib.validate import Validator

from helpers import PACK_FIXTURE, REPO, glb_bytes, good_glb, tmp_repo, write

repo = Repo(REPO)
SCHEMA_DIR = REPO / "danbyte" / "schema"


def _glb(seed: str) -> bytes:
    doc = good_glb(names=("cover:cap",))
    doc["asset"]["generator"] = seed  # distinct bytes per part
    return glb_bytes(doc)


def _part(name: str, blob: bytes, **over) -> dict:
    part = {"name": name, "file": f"port-parts/{name}.glb", "opening_mm": [14.1, 13.7],
            "depth_mm": 15.3, "pitch_mm": [14.1, 13.7], "leds": [], "port_types": [f"{name}-type"],
            "comments": f"{name} part", "sha256": hashlib.sha256(blob).hexdigest()}
    part.update(over)
    return part


def _index(parts) -> str:
    return pp.dump_index(parts)


# -- the schema -------------------------------------------------------------


def _schema_errors(doc):
    return schemas.messages(schemas.validator(SCHEMA_DIR, pp.SCHEMA), doc)


def test_the_library_index_matches_its_schema():
    doc = pp.load_index(pp.index_path(repo.danbyte))
    assert _schema_errors(doc) == []
    assert len(pp.parts_of(doc)) == 16


@pytest.mark.parametrize("change, fragment", [
    ({"name": "RJ45"}, "name"),
    ({"file": "models/rj45.glb"}, "file"),
    ({"file": "port-parts/rj45.gltf"}, "file"),
    ({"opening_mm": [0.5, 13.7]}, "opening_mm"),
    ({"opening_mm": [14.1]}, "opening_mm"),
    ({"depth_mm": 500}, "depth_mm"),
    ({"pitch_mm": [14.1, 250]}, "pitch_mm"),
    ({"seat_mm": [-80, 0]}, "seat_mm"),
    ({"sha256": "E47B"}, "sha256"),
    ({"port_types": ["1000BASE-T"]}, "port_types"),
    ({"colour": "red"}, "colour"),
])
def test_the_schema_rejects_a_bad_part(change, fragment):
    blob = _glb("x")
    good = {"version": 1, "parts": [_part("rj45", blob)]}
    assert _schema_errors(good) == []
    bad = {"version": 1, "parts": [{**_part("rj45", blob), **change}]}
    errs = _schema_errors(bad)
    assert errs and any(fragment in e for e in errs), errs


def test_the_schema_rejects_a_part_without_a_sha_and_a_bad_version():
    part = _part("rj45", _glb("x"))
    del part["sha256"]
    assert any("sha256" in e for e in _schema_errors({"version": 1, "parts": [part]}))
    assert _schema_errors({"version": 2, "parts": []})


# -- validate ---------------------------------------------------------------


def _lib(tmp_path, parts, blobs) -> Repo:
    root = tmp_repo(tmp_path)
    folder = root / "danbyte" / "port-parts"
    folder.mkdir(parents=True)
    for name, blob in blobs.items():
        (folder / f"{name}.glb").write_bytes(blob)
    (folder / "index.yaml").write_text(_index(parts), encoding="utf-8")
    return Repo(root)


def test_validate_checks_files_sha_and_names(tmp_path):
    a, b = _glb("a"), _glb("b")
    parts = [_part("rj45", a), _part("sfp", b, sha256="0" * 64),
             _part("qsfp", a, file="port-parts/missing.glb"), _part("rj45", a)]
    repo_ = _lib(tmp_path, parts, {"rj45": a, "sfp": b, "stray": b})
    write(repo_.danbyte / "packs/pp/pack.yaml", "id: pp\nname: P\nversion: 1.0.0\nlicense: CC-BY-4.0\n"
          "author: A\nport_parts: [rj45, usb-c]\n")
    results = {r.rel: r for r in Validator(repo_).run()}
    r = results["danbyte/port-parts/index.yaml"]
    assert any(e.startswith("sfp: sha256") for e in r.errors), r.errors
    assert any(e.startswith("qsfp: port-parts/missing.glb is missing") for e in r.errors), r.errors
    assert "rj45: named twice" in r.errors
    assert any("stray.glb: no part names it" in w for w in r.warnings)
    assert any("usb-c is not in" in e for e in results["danbyte/packs/pp/pack.yaml"].errors)
    # A changed part file selects the index and the packs that ship it.
    sel = Validator(repo_).run([str(repo_.danbyte / "port-parts/rj45.glb")])
    assert sorted(x.rel for x in sel) == ["danbyte/packs/pp/pack.yaml", "danbyte/port-parts/index.yaml"]


def test_a_good_library_index_validates(tmp_path):
    a = _glb("a")
    repo_ = _lib(tmp_path, [_part("rj45", a)], {"rj45": a})
    [r] = [x for x in Validator(repo_).run() if x.rel == "danbyte/port-parts/index.yaml"]
    assert r.errors == [] and r.warnings == []


# -- split-pack ---------------------------------------------------------------


def _pack(tmp_path, parts, blobs, *, with_type=True):
    pack = tmp_path / "pack"
    write(pack / "pack.yaml", "id: acme-pack\nname: Acme\nversion: 1.2.3\nlicense: CC-BY-4.0\nauthor: A\n"
          + ("types: {accessory: [PLUG-X]}\n" if with_type else "types: {}\n"))
    if with_type:
        write(pack / "accessory-types/Acme/PLUG-X.yaml", "name: PLUG-X\nkind: plug\nconnector: rj45\n"
              "fits: [1000base-t]\nmodel3d:\n  file: models/Acme/PLUG-X.glb\n")
        (pack / "models/Acme").mkdir(parents=True)
        (pack / "models/Acme/PLUG-X.glb").write_bytes(glb_bytes(good_glb(names=("cable",))))
    (pack / "port-parts").mkdir(parents=True)
    for name, blob in blobs.items():
        (pack / "port-parts" / f"{name}.glb").write_bytes(blob)
    write(pack / "port-parts/index.yaml", "# a comment the pack writes\n" + _index(parts))
    return pack


def test_split_copies_port_parts_and_updates_by_name(tmp_path):
    old_rj45, new_rj45, sfp, keep = _glb("rj45-old"), _glb("rj45-new"), _glb("sfp"), _glb("keep")
    repo_ = _lib(tmp_path, [_part("keep", keep), _part("rj45", old_rj45, depth_mm=10)],
                 {"keep": keep, "rj45": old_rj45})
    pack = _pack(tmp_path, [_part("rj45", new_rj45), _part("sfp", sfp)], {"rj45": new_rj45, "sfp": sfp})
    rep = split_pack(repo_, pack, force=True)
    assert rep.problems == []
    assert rep.counts["port-part"] == 2
    assert not any("port-parts" in n and "not copied" in n for n in rep.notes)
    doc = pp.load_index(pp.index_path(repo_.danbyte))
    parts = pp.parts_of(doc)
    # The part already there is updated in place, the new one added after.
    assert [p["name"] for p in parts] == ["keep", "rj45", "sfp"]
    assert parts[1] == _part("rj45", new_rj45)
    assert (repo_.danbyte / "port-parts/rj45.glb").read_bytes() == new_rj45
    assert (repo_.danbyte / "port-parts/sfp.glb").read_bytes() == sfp
    text = (repo_.danbyte / "port-parts/index.yaml").read_text()
    assert text.startswith("# yaml-language-server: $schema=../schema/port-parts.schema.json\n")
    # One pack from the folder: it ships the parts it brought.
    pk = m.load_file(repo_.danbyte / "packs/acme-pack/pack.yaml")
    assert pk["port_parts"] == ["rj45", "sfp"]
    results = Validator(repo_).run()
    assert all(r.ok for r in results), [(r.rel, r.errors) for r in results if not r.ok]


def test_split_refuses_a_part_whose_sha_is_wrong(tmp_path):
    good, bad = _glb("good"), _glb("bad")
    repo_ = Repo(tmp_repo(tmp_path))
    pack = _pack(tmp_path, [_part("rj45", good), _part("sfp", bad, sha256="1" * 64)],
                 {"rj45": good, "sfp": bad})
    rep = split_pack(repo_, pack)
    assert any(p.startswith("port part sfp: sha256") for p in rep.problems)
    assert not (repo_.danbyte / "port-parts/sfp.glb").exists()
    assert [p["name"] for p in pp.parts_of(pp.load_index(pp.index_path(repo_.danbyte)))] == ["rj45"]


def test_split_existing_part_file_needs_force(tmp_path):
    old, new = _glb("old"), _glb("new")
    repo_ = _lib(tmp_path, [_part("rj45", old)], {"rj45": old})
    pack = _pack(tmp_path, [_part("rj45", new)], {"rj45": new})
    rep = split_pack(repo_, pack)
    assert any("danbyte/port-parts/rj45.glb exists and differs" in p for p in rep.problems)
    assert pp.parts_of(pp.load_index(pp.index_path(repo_.danbyte)))[0]["sha256"] == _part("rj45", old)["sha256"]


def test_rules_put_port_parts_in_their_own_pack(tmp_path):
    a = _glb("a")
    repo_ = Repo(tmp_repo(tmp_path))
    pack = _pack(tmp_path, [_part("rj45", a)], {"rj45": a})
    rules = write(tmp_path / "rules.yaml", "packs:\n"
                  "  acme-plugs: {name: Acme plugs, requires: [port-parts]}\n"
                  "  port-parts: {name: Port parts, port_parts: true}\n"
                  "rules:\n  - match: \"pluggable/Acme/*\"\n    pack: acme-plugs\n")
    rep = split_pack(repo_, pack, rules_path=rules)
    assert rep.problems == []
    parts_pack = m.load_file(repo_.danbyte / "packs/port-parts/pack.yaml")
    assert parts_pack["port_parts"] == ["rj45"] and "types" not in parts_pack
    plugs = m.load_file(repo_.danbyte / "packs/acme-plugs/pack.yaml")
    assert plugs["requires"] == ["port-parts"] and "port_parts" not in plugs
    files, facts = build_pack.pack_files(repo_, "port-parts")
    assert sorted(files) == ["pack.yaml", "port-parts/index.yaml", "port-parts/rj45.glb"]
    assert facts["counts"] == {"port-part": 1}


# -- build-pack ---------------------------------------------------------------


def test_the_port_parts_pack_ships_every_part_with_its_index():
    files, facts = build_pack.pack_files(repo, "port-parts")
    manifest = m.load_yaml(files["pack.yaml"].decode())
    listed = m.load_file(repo.danbyte / "packs/port-parts/pack.yaml")["port_parts"]
    assert manifest["types"] == {} and "port_parts" not in manifest and "format" not in manifest
    assert manifest["version"] == m.load_file(PACK_FIXTURE / "pack.yaml")["version"]
    index = m.load_yaml(files[pp.INDEX].decode())
    assert index["version"] == 1
    assert [p["name"] for p in index["parts"]] == listed == facts["port_parts"]
    for part in index["parts"]:
        assert hashlib.sha256(files[part["file"]]).hexdigest() == part["sha256"], part["name"]
    assert facts["counts"] == {"port-part": len(listed)}
    assert set(files) == {"pack.yaml", pp.INDEX} | {p["file"] for p in index["parts"]}


def test_the_built_index_is_the_packs_own():
    # Shipped as the 3D workflow wrote it: the parts of the pack it came from.
    files, _ = build_pack.pack_files(repo, "port-parts")
    got = m.load_yaml(files[pp.INDEX].decode())
    want = m.load_file(PACK_FIXTURE / pp.INDEX)
    assert got == want


def test_a_part_whose_file_is_not_the_index_sha_is_not_built(tmp_path):
    a, b = _glb("a"), _glb("b")
    repo_ = _lib(tmp_path, [_part("rj45", a)], {"rj45": b})
    write(repo_.danbyte / "packs/pp/pack.yaml", "id: pp\nname: P\nversion: 1.0.0\nlicense: CC-BY-4.0\n"
          "author: A\nport_parts: [rj45]\n")
    with pytest.raises(build_pack.PackBuildError) as exc:
        build_pack.pack_files(repo_, "pp")
    assert "sha256" in exc.value.problems[0]


SWITCHES_AND_PANELS = ["cisco-catalyst-9200", "cisco-catalyst-9300", "cisco-catalyst-9500",
                       "cisco-catalyst-3650", "netgear-switches", "hpe-aruba-5400",
                       "allied-telesis-switches", "generic-panels", "generic-modular"]


@pytest.mark.parametrize("pid", SWITCHES_AND_PANELS)
def test_switch_and_panel_packs_require_port_parts(pid):
    pack = m.load_file(repo.danbyte / f"packs/{pid}/pack.yaml")
    assert "port-parts" in pack["requires"]
    files, _ = build_pack.pack_files(repo, pid)
    assert m.load_yaml(files["pack.yaml"].decode())["requires"] == pack["requires"]
    assert not any(f.startswith("port-parts/") for f in files)


def test_only_the_port_parts_pack_ships_them():
    for path, data, _err in repo.packs():
        assert bool(data.get("port_parts")) == (path.parent.name == "port-parts"), path


def test_bundles_carry_the_port_parts_pack():
    files, facts = build_pack.bundle_files(repo, "cisco-catalyst")
    assert facts["includes"].index("port-parts") < facts["includes"].index("cisco-catalyst-9300")
    own, _ = build_pack.pack_files(repo, "port-parts")
    for rel, blob in own.items():
        assert files[f"packs/port-parts/{rel}"] == blob
    z = zipfile.ZipFile(io.BytesIO(build_pack.zip_bytes(files, "b")))
    assert "b/packs/port-parts/port-parts/rj45.glb" in z.namelist()


# -- the catalog ----------------------------------------------------------------


def test_packs_json_lists_the_port_parts_pack(tmp_path):
    out = tmp_path / "site"
    res = catalog.build(repo, out, today=dt.date(2026, 12, 6), copy_assets=False, build_packs=True)
    assert res["problems"] == []
    assert catalog.check(repo, out) == []
    rows = {r["id"]: r for r in json.loads((out / "packs.json").read_text())["packs"]}
    row = rows["port-parts"]
    assert row["kind"] == "pack" and row["counts"] == {"port-part": 16}
    assert row["port_parts"][0] == "rj45" and len(row["port_parts"]) == 16
    assert "port-parts" in rows["cisco-catalyst-9300"]["requires"]
    assert "port_parts" not in rows["cisco-catalyst-9300"]
    assert rows["cisco-catalyst"]["counts"]["port-part"] == 16
    assert (out / row["file"]).is_file()
