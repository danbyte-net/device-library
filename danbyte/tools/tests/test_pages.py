"""The copy of the catalog on GitHub Pages, without what only newer Danbytes use."""
import json

from danbyte_lib import pages


def _row(vendor, name, packs, photo):
    slug = name.lower()
    return {"id": f"device/{vendor}/{name}", "vendor_slug": vendor.lower(), "category": "ups", "family": "F",
            "has_3d": True, "packs": [{"id": p} for p in packs], "model_url": f"assets/{name}.glb",
            "far_url": None, "models": {"hq": None}, "photos": {"front": photo},
            "item": f"items/{slug}.json", "definition": f"items/{slug}.yaml"}


def test_newer_packs_and_their_entries_are_left_out(tmp_path):
    rows = [_row("Old", "A", ["old"], "assets/shared.webp"),
            _row("Old", "B", ["old", "new"], "assets/b.webp"),
            _row("New", "C", ["new"], "assets/shared.webp"),
            _row("Old", "D", [], "assets/d.webp")]
    docs = {"packs.json": {"packs": [{"id": "old", "file": "packs/old.zip"}],
                           "newer_packs": [{"id": "new", "file": "packs/new.zip"}]},
            "catalog.json": {"count": 4, "entries": rows},
            "vendors.json": {"vendors": [{"slug": "old", "count": 3}, {"slug": "new", "count": 1}]}}
    names = {"packs/old.zip", "packs/new.zip"}
    for r in rows:
        names |= {r["item"], r["definition"], r["model_url"], r["photos"]["front"]}
    for n in names:
        (tmp_path / n).parent.mkdir(exist_ok=True)
        (tmp_path / n).write_text("x")
    for n, d in docs.items():
        (tmp_path / n).write_text(json.dumps(d))

    assert pages.trim(tmp_path) == {"packs": 1, "entries": 1, "files": 4}
    left = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()} - set(docs)
    assert left == names - {"packs/new.zip", "items/c.json", "items/c.yaml", "assets/C.glb"}
    got = {n: json.loads((tmp_path / n).read_text()) for n in docs}
    assert got["packs.json"]["newer_packs"] == [] and len(got["packs.json"]["packs"]) == 1
    assert [r["id"][-1] for r in got["catalog.json"]["entries"]] == ["A", "B", "D"]
    assert got["catalog.json"]["count"] == 3
    assert [(v["slug"], v["count"]) for v in got["vendors.json"]["vendors"]] == [("old", 3)]
