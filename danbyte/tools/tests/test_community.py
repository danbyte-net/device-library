import datetime as dt
import hashlib
import json
import zipfile

import pytest

from danbyte_lib import catalog, community
from danbyte_lib.repo import Repo

from helpers import REPO, tmp_repo, write

DAY = dt.date(2026, 12, 22)
DEVICE = "manufacturer: Acme\nmodel: {model}\nslug: acme-{slug}\n{extra}u_height: 1\n"


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    out = tmp_path_factory.mktemp("community")
    res = catalog.build(Repo(REPO), out, today=DAY, copy_assets=False, copy_community=False)
    return json.loads((out / "community.json").read_text()), res, out


def _rows(doc):
    return [dict(zip(doc["fields"], r), maker=m) for m, rows in doc["makers"].items() for r in rows]


def test_the_real_index(index):
    doc, res, out = index
    rows = _rows(doc)
    assert doc["count"] == len(rows) == res["community"] > 15000
    assert catalog.check(Repo(REPO), out) == []
    c9606 = [r for r in rows if r["part_number"] == "C9606R"]
    assert c9606 == [{"kind": "device", "file": "device-types/Cisco/C9606R.yaml",
                      "model": "Catalyst 9606R", "part_number": "C9606R", "slug": "cisco-c9606r",
                      "u_height": 8, "ports": 0, "bays": 11, "maker": "Cisco",
                      "hash": hashlib.sha256((REPO / "device-types/Cisco/C9606R.yaml").read_bytes())
                      .hexdigest()[:8]}]


def test_nothing_is_in_both_lists(index):
    doc, _, out = index
    ours = json.loads((out / "catalog.json").read_text())["entries"]
    ours = [e for e in ours if e["packs"] and e["kind"] in ("device", "module")]
    parts = {(e["kind"], e["vendor"].lower(), e["part_number"].lower())
             for e in ours if e["part_number"]}
    slugs = {(e["kind"], e["vendor"].lower(), e["slug"].lower()) for e in ours}
    files = {e["upstream"] for e in ours}
    for r in _rows(doc):
        key = (r["kind"], r["maker"].lower())
        assert (*key, r["part_number"].lower()) not in parts
        assert (*key, r["slug"].lower()) not in slugs
        assert r["file"] not in files


def _small(tmp_path):
    root = tmp_repo(tmp_path)
    write(root / "device-types/Acme/A 1.yaml", DEVICE.format(
        model="A 1", slug="a-1", extra="part_number: A1-X\n")
        + "interfaces:\n  - {name: e1, type: 1000base-t}\n  - {name: lo, type: virtual}\n"
          "front-ports:\n  - {name: f1, type: 8p8c}\n"
          "module-bays:\n  - {name: b1}\ndevice-bays:\n  - {name: d1}\n")
    write(root / "device-types/Acme/A2.yaml", DEVICE.format(model="A2", slug="a2", extra=""))
    write(root / "module-types/Acme/M1.yaml", "manufacturer: Acme\nmodel: M1\n")
    return root


def test_what_a_row_says(tmp_path):
    root = _small(tmp_path)
    out = tmp_path / "out"
    catalog.build(Repo(root), out, today=DAY)
    a1, a2, m1 = _rows(json.loads((out / "community.json").read_text()))
    assert (a1["part_number"], a1["ports"], a1["bays"]) == ("A1-X", 2, 2)
    assert (a2["part_number"], a2["ports"], a2["u_height"]) == ("", 0, 1)
    assert (m1["kind"], m1["u_height"], m1["slug"]) == ("module", None, "")
    # The YAML is upstream's, byte for byte, loose and in both zips.
    src = (root / "device-types/Acme/A 1.yaml").read_bytes()
    assert (out / "community" / a1["file"]).read_bytes() == src
    for name in ("all.zip", "makers/acme.zip"):
        with zipfile.ZipFile(out / "community" / name) as z:
            assert z.read("community/" + a1["file"]) == src
            assert json.loads(z.read("community.json"))["count"] == 3


def test_a_type_with_a_danbyte_version_is_left_out(tmp_path):
    root = _small(tmp_path)
    repo = Repo(root)
    row = {"kind": "device", "vendor": "ACME", "part_number": "a1-x", "slug": "other",
           "upstream": None, "packs": [{"id": "p"}]}

    def left(**change):
        makers, _ = community.collect(repo, [{**row, **change}])
        return [r[2] for rows in makers.values() for r in rows]

    assert left() == ["A2", "M1"]
    assert left(part_number=None, slug="acme-a2") == ["A 1", "M1"]
    assert left(part_number=None, upstream="module-types/Acme/M1.yaml") == ["A 1", "A2"]
    # In no pack, or another kind of thing: Danbyte doesn't list that one.
    assert left(packs=[]) == left(kind="module") == ["A 1", "A2", "M1"]


def test_building_twice_gives_the_same_bytes_and_drops_what_left(tmp_path):
    root = _small(tmp_path)
    out = tmp_path / "out"

    def built():
        catalog.build(Repo(root), out, today=DAY)
        return {p.relative_to(out).as_posix(): p.read_bytes()
                for p in out.rglob("*") if p.is_file()}

    first = built()
    assert built() == first
    (root / "device-types/Acme/A2.yaml").unlink()
    assert "community/device-types/Acme/A2.yaml" in first
    assert "community/device-types/Acme/A2.yaml" not in built()


def test_a_broken_file_is_reported_and_skipped(tmp_path):
    root = _small(tmp_path)
    write(root / "device-types/Acme/bad.yaml", "manufacturer: [Acme\n")
    write(root / "device-types/Acme/empty.yaml", "model: X\n")
    makers, problems = community.collect(Repo(root), [])
    assert len(makers["Acme"]) == 3 and len(problems) == 2
