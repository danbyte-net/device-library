"""Packs that need a certain Danbyte: kept away from the versions before it."""
import json

from danbyte_lib import build_pack, catalog
from danbyte_lib import merge as m
from danbyte_lib.repo import Repo
from danbyte_lib.validate import Validator

from helpers import REPO


class _Gated(Repo):
    """The library with ``min_danbyte`` on some of its packs and bundles."""
    least: dict = {}

    def _with(self, rows):
        for path, data, error in rows:
            data = {k: v for k, v in data.items() if k != "min_danbyte"}
            if path.parent.name in self.least:
                data["min_danbyte"] = self.least[path.parent.name]
            yield path, data, error

    def packs(self):
        return list(self._with(super().packs()))

    def bundles(self):
        return list(self._with(super().bundles()))


def _repo(**least):
    repo = _Gated(REPO)
    repo.least = {k.replace("_", "-"): v for k, v in least.items()}
    return repo


def test_the_zip_says_which_danbyte_it_needs():
    files, facts = build_pack.pack_files(_repo(port_parts="0.24.0"), "port-parts")
    assert facts["min_danbyte"] == "0.24.0"
    assert m.load_yaml(files["pack.yaml"].decode())["min_danbyte"] == "0.24.0"
    files, facts = build_pack.pack_files(_repo(), "port-parts")
    assert facts["min_danbyte"] == "" and b"min_danbyte" not in files["pack.yaml"]


def test_older_versions_do_not_see_it_in_packs_json(tmp_path, monkeypatch):
    seen = {"id": "", "name": "", "description": "", "version": "1", "license": "x", "author": "x",
            "requires": [], "includes": [], "counts": {}, "size": 1, "sha256": "0", "file": "a.zip"}
    repo = _repo(port_parts="0.24.0", cisco_catalyst="0.25.0")

    def built(rows):
        least = {p.parent.name: (d or {}).get("min_danbyte", "") for p, d, _e in rows}
        return lambda _repo, pid, _out: {**seen, "id": pid, "min_danbyte": least[pid]}

    monkeypatch.setattr(build_pack, "build", built(repo.packs()))
    monkeypatch.setattr(build_pack, "build_bundle", built(repo.bundles()))
    catalog.build(repo, tmp_path, copy_assets=False, copy_community=False, build_packs=True)
    doc = json.loads((tmp_path / "packs.json").read_text())
    assert {p["id"]: p["min_danbyte"] for p in doc["newer_packs"]} == {
        "port-parts": "0.24.0", "cisco-catalyst": "0.25.0"}
    old = {p["id"] for p in doc["packs"]}
    assert "cisco-optics" in old and not old & {"port-parts", "cisco-catalyst"}
    assert all("min_danbyte" not in p for p in doc["packs"])
    assert [x for x in catalog.check(repo, tmp_path) if "packs.json" in x] == []


def test_what_older_versions_get_cannot_need_a_newer_pack():
    repo = _repo(cisco_optics="0.24.0")
    v = Validator(repo)
    path = REPO / "danbyte/bundles/cisco-catalyst/bundle.yaml"
    doc = m.load_file(path)
    want = "includes: cisco-optics needs Danbyte 0.24.0"
    assert any(want in e for e in v.bundle(path, doc, None).errors)
    assert any(want in e for e in v.bundle(path, {**doc, "min_danbyte": "0.9.0"}, None).errors)
    assert v.bundle(path, {**doc, "min_danbyte": "0.24.0"}, None).errors == []
    path = REPO / "danbyte/packs/access-points/pack.yaml"
    doc = {**m.load_file(path), "requires": ["generic-connectors", "cisco-optics"]}
    assert any("requires: cisco-optics needs Danbyte 0.24.0" in e for e in v.pack(path, doc, None).errors)


def test_a_version_has_three_numbers():
    v = Validator(Repo(REPO))
    path = REPO / "danbyte/packs/port-parts/pack.yaml"
    for bad in ("0.24", 0.24, "0.24.0-dev1", "v0.24.0"):
        assert v.pack(path, {**m.load_file(path), "min_danbyte": bad}, None).errors, bad
