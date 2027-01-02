"""Every type converted from a source pack merges back to that pack's own
(edit-in-place) YAML: same interfaces, bays, power ports, model3d.

The fixtures are each source's YAML files as split, copied unchanged but where
the library edits a file by hand: e.g. cisco-catalyst-9500's N3048
`rack_mount: front`, which no rack_mount reads (left out of its overlay).
siemens-industrial's, tplink-omada's, eaton-power's, apc-pdu's and
schneider-galaxy's are their own files."""
import json

import pytest

from danbyte_lib import cli
from danbyte_lib import merge as m
from danbyte_lib.repo import Repo
from danbyte_lib.split_pack import comparable, normalise

from helpers import PACK_FIXTURE, PACK_SOURCES, REPO, SOURCES

repo = Repo(REPO)


def _each(pattern):
    return [p for src in SOURCES.values() for p in sorted(src.glob(pattern))]


PAIRS = [("device", p) for p in _each("device-types/*/*.yaml")] + \
        [("module", p) for p in _each("module-types/*/*.yaml")]


def _ids(pairs):
    return [f"{k}/{p.parent.name}/{p.stem}" for k, p in pairs]


@pytest.mark.parametrize("kind, src", PAIRS, ids=_ids(PAIRS))
def test_type_merges_back_to_the_pack_file(kind, src):
    entry = repo.find(f"{kind}/{src.parent.name}/{src.stem}")
    assert entry.error is None
    merged = entry.merged(strict=True)
    want = normalise(m.load_file(src), kind)
    for key in ("interfaces", "module-bays", "power-ports", "console-ports", "power-outlets", "model3d",
                "rack_mount"):
        assert merged.get(key) == want.get(key), key
    assert comparable(merged) == comparable(want)
    # and the pack's own paths come back with --pack-paths
    assert m.rewrite_paths(merged, "assets/", "models/").get("model3d") == m.load_file(src).get("model3d")


@pytest.mark.parametrize("ref", ["Cisco/C9300-24P", "Cisco/C9300-48P", "Cisco/C9300L-24P-4G"])
def test_preview_of_c9300_overlays_matches_the_pack(ref, capsys):
    assert cli.main(["--root", str(REPO), "preview", ref, "--json", "--pack-paths"]) == 0
    got = json.loads(capsys.readouterr().out)
    want = m.load_file(PACK_FIXTURE / "device-types" / f"{ref}.yaml")
    got.pop("meta", None)
    want.pop("meta", None)
    assert got == want


ACC = _each("accessory-types/*/*.yaml")


@pytest.mark.parametrize("src", ACC, ids=[f"{p.parent.name}/{p.stem}" for p in ACC])
def test_pluggable_is_the_accessory(src):
    e = repo.find(f"pluggable/{src.parent.name}/{src.stem}")
    got = {k: v for k, v in e.data.items() if k not in ("format", "meta")}
    want = {k: v for k, v in m.load_file(src).items() if k != "meta"}
    assert m.rewrite_paths(got, "assets/", "models/") == want
    assert e.data["meta"]["category"] == "pluggable"


CABLES = _each("cable-types/*/*.yaml")


@pytest.mark.parametrize("src", CABLES, ids=[p.stem for p in CABLES])
def test_cables_are_the_packs(src):
    e = repo.find(f"cable/{src.parent.name}/{src.stem}")
    got, want = ({k: v for k, v in d.items() if k not in ("format", "meta")}
                 for d in (e.data, m.load_file(src)))
    assert got == want


KITS = _each("rack-kits/*/*/kit.yaml")
RACKS = _each("rack-types/*/*.yaml")


@pytest.mark.parametrize("src", KITS + RACKS, ids=[p.parent.name if p.name == "kit.yaml" else p.stem
                                                    for p in KITS + RACKS])
def test_racks_are_the_pack_racks(src):
    if src.name == "kit.yaml":
        e = repo.find(f"rack-kit/{src.parent.parent.name}/{src.parent.name}")
    else:
        e = repo.find(f"rack-type/{src.parent.name}/{src.stem}")
    got = {k: v for k, v in e.data.items() if k not in ("format", "meta")}
    want = {k: v for k, v in m.load_file(src).items() if k != "meta"}
    assert m.rewrite_paths(got, "assets/", "models/") == want


def test_pack_lists_every_converted_entry():
    # Each source folder is split into one or more library packs, each at the
    # source's version: together they list every entry of the source, each at
    # least once. Every library pack comes from a source.
    listed: dict[str, dict[str, set]] = {name: {} for name in SOURCES}
    ids = set()
    for path in sorted((REPO / "danbyte/packs").glob("*/pack.yaml")):
        pack = m.load_file(path)
        ids.add(pack["id"])
        assert pack["id"] in PACK_SOURCES, path
        source = PACK_SOURCES[pack["id"]]
        src = m.load_file(SOURCES[source] / "pack.yaml")
        assert pack["version"] == src["version"], path
        for need in pack.get("requires", []):
            assert (REPO / "danbyte/packs" / need / "pack.yaml").is_file(), (path, need)
        for kind, refs in pack.get("types", {}).items():
            listed[source].setdefault(kind, set()).update(r.split("/", 1)[1] for r in refs)
    assert len(ids) == len(list((REPO / "danbyte/packs").glob("*/pack.yaml")))
    assert set(PACK_SOURCES) == ids
    for source, folder in SOURCES.items():
        src = m.load_file(folder / "pack.yaml")
        # The source names its rack kits and types under either spelling.
        for kind, keys in (("device", ("device",)), ("module", ("module",)), ("pluggable", ("accessory",)), ("cable", ("cable",)),
                           ("rack-kit", ("rack-kit", "rack_kit")),
                           ("rack-type", ("rack-type", "rack_type", "rack"))):
            named = next((src["types"][k] for k in keys if k in src["types"]), None)
            if named is not None:
                assert listed[source][kind] == set(named), (source, kind)


def test_every_addition_says_why():
    for e in repo.entries(("device", "module")):
        for row in m.additions(e.data):
            if row["action"] in ("add", "remove"):
                assert row.get("why"), (e.rel, row)
                assert "no reason recorded" not in row["why"], (e.rel, row)


def test_port_parts_are_the_packs():
    # The library keeps the pack's port parts as the pack wrote them, and
    # each model is the file its sha256 names.
    from danbyte_lib import port_parts as pp

    want = pp.parts_of(m.load_file(PACK_FIXTURE / pp.INDEX))
    got = pp.parts_of(pp.load_index(pp.index_path(repo.danbyte)))
    assert {p["name"]: p for p in got} == {p["name"]: p for p in want}
    for p in got:
        assert pp.sha256((repo.danbyte / p["file"]).read_bytes()) == p["sha256"], p["name"]
