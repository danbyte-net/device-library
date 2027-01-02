"""Pictures of rack types and rack kits: schema, files, pack paths, catalog."""
import datetime as dt

import pytest

from danbyte_lib import catalog
from danbyte_lib import merge as m
from danbyte_lib.repo import Repo
from danbyte_lib.validate import Validator, _asset_refs

from helpers import glb_bytes, good_glb, tmp_repo, write

ISO = "assets/Acme/R42.iso.webp"
TYPE = f"""manufacturer: Acme
model: R42
slug: acme-r42
form_factor: 4-post-cabinet
width: 19
u_height: 42
meta: {{category: rack}}
renders: {{iso: {ISO}}}
"""
KIT = f"""name: CAB
frame: cabinet
meta: {{category: rack-kit}}
model3d: {{file: assets/Acme/CAB.kit.glb, renders: {{iso: {ISO}}}}}
"""


def _repo(tmp_path, picture=True) -> Repo:
    root = tmp_repo(tmp_path)
    write(root / "danbyte/racks/types/Acme/R42.yaml", TYPE)
    write(root / "danbyte/racks/kits/Acme/CAB/kit.yaml", KIT)
    (root / "danbyte/assets/Acme").mkdir(parents=True, exist_ok=True)
    (root / "danbyte/assets/Acme/CAB.kit.glb").write_bytes(glb_bytes(good_glb()))
    if picture:
        (root / f"danbyte/{ISO}").write_bytes(b"webp")
    return Repo(root)


def _errors(repo, rel):
    [r] = Validator(repo).run([str(repo.danbyte / rel)])
    return r.errors


@pytest.mark.parametrize("rel", ["racks/types/Acme/R42.yaml", "racks/kits/Acme/CAB/kit.yaml"])
def test_a_picture_is_allowed_and_must_be_there(tmp_path, rel):
    assert not [e for e in _errors(_repo(tmp_path / "a"), rel) if "renders" in e or "iso" in e]
    assert any("is missing" in e and "renders.iso" in e
               for e in _errors(_repo(tmp_path / "b", picture=False), rel))


@pytest.mark.parametrize("kind", ["rack-type", "rack-kit"])
def test_the_catalog_shows_it(tmp_path, kind):
    repo = _repo(tmp_path)
    [e] = repo.entries((kind,))
    row, _ = catalog.row_of(repo, e, {}, dt.date(2027, 1, 2))
    assert row["thumbnail"] == ISO and row["has_photos"]


def test_it_moves_with_the_pack():
    for doc in ({"renders": {"iso": ISO}},
                {"model3d": {"file": "assets/Acme/CAB.kit.glb", "renders": {"iso": ISO}}}):
        assert ISO in _asset_refs(doc)
        moved = m.rewrite_paths(doc, "assets/", "models/")
        assert m.renders_of(moved) == {"iso": "models/Acme/R42.iso.webp"}
        assert m.rewrite_paths(moved, "models/", "assets/") == doc
