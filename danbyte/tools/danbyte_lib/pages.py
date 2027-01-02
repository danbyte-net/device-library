"""Make the built catalog small enough for GitHub Pages, which takes 1 GB.

Pages serves Danbyte 0.23 and older; newer versions read library.danbyte.net,
which has everything. So the packs with a ``min_danbyte``, and the entries that
are only in those, are left out here.

    python -m danbyte_lib.pages site-data

It changes the folder it is given. The standard library is enough.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def _files(row: dict) -> set[str]:
    names = [row["model_url"], row["far_url"], row["models"]["hq"], *row["photos"].values()]
    return {n for n in names if n and "://" not in n}


def _vendors(rows: list[dict], old: list[dict]) -> list[dict]:
    out = []
    for v in old:
        mine = [r for r in rows if r["vendor_slug"] == v["slug"]]
        if not mine:
            continue
        cats: dict[str, int] = {}
        for r in mine:
            cats[r["category"]] = cats.get(r["category"], 0) + 1
        out.append({**v, "count": len(mine), "categories": cats,
                    "families": sorted({r["family"] for r in mine if r["family"]}),
                    "with_3d": sum(bool(r["has_3d"]) for r in mine)})
    return out


def trim(site: Path) -> dict:
    """Take the newer packs out of ``site``. Returns what went."""
    def read(name):
        return json.loads((site / name).read_text(encoding="utf-8"))

    def write(name, doc):
        (site / name).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    packs, catalog, vendors = read("packs.json"), read("catalog.json"), read("vendors.json")
    newer = {p["id"] for p in packs["newer_packs"]}
    gone = [r for r in catalog["entries"] if r["packs"] and {p["id"] for p in r["packs"]} <= newer]
    ids = {r["id"] for r in gone}
    rows = [r for r in catalog["entries"] if r["id"] not in ids]
    kept = set().union(*(_files(r) for r in rows))
    files = {p["file"] for p in packs["newer_packs"]}
    for r in gone:
        files |= {r["item"], r["definition"]} | (_files(r) - kept)
    for name in files:
        (site / name).unlink(missing_ok=True)
    write("packs.json", {**packs, "newer_packs": []})
    write("catalog.json", {**catalog, "count": len(rows), "entries": rows})
    write("vendors.json", {**vendors, "vendors": _vendors(rows, vendors["vendors"])})
    return {"packs": len(newer), "entries": len(gone), "files": len(files)}


if __name__ == "__main__":
    print("Left out for GitHub Pages:", trim(Path(sys.argv[1])))
