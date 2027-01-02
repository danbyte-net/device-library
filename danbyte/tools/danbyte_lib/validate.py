"""``danbyte-lib validate``: schema, names against upstream, the merged record
against NetBox's own schema, and the glb hand-over checks."""
from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import glb as g
from . import merge as m
from . import port_parts as pp
from . import schemas
from .catalog import ends_of
from .repo import KIND_DIRS, KIND_SCHEMAS, TYPES_NEW, Entry, Repo, RepoError

PORT_SECTIONS = ("interfaces", "console-ports", "console-server-ports", "aux-ports", "power-ports",
                 "power-outlets", "front-ports", "rear-ports")
RACK_KINDS = ("blanking", "cable-manager", "shelf")
_LANE = re.compile(r":[2-8]$")


def _lane_port(name: str, ports: set[str]) -> str:
    """The port an LED name lights: a QSFP's lanes 2-8 light as
    ``led:port:<interface>:<lane>``, lane 1 as the port itself."""
    base = _LANE.sub("", name)
    return base if base != name and base in ports else name


@dataclass
class Result:
    rel: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _names(doc: dict, sections) -> set[str]:
    out = set()
    for s in sections:
        for item in doc.get(s) or []:
            if isinstance(item, dict) and item.get("name") is not None:
                out.add(str(item["name"]))
    return out


def _budget_of(entry: Entry) -> str | None:
    if entry.kind == "device":
        return "chassis"
    if entry.kind == "module":
        return "module"
    if entry.kind == "rack-kit":
        return "rack-kit"
    if entry.kind == "pluggable":
        kind = entry.data.get("kind")
        if kind in RACK_KINDS:
            return "rack-part"
        return kind if kind in g.BUDGETS else None
    return None


def _too_new(key: str, pid: str, pack: dict, owner: dict) -> list[str]:
    """A pack or bundle that older Danbytes get, naming one they don't."""
    def parts(doc: dict) -> tuple[int, ...]:
        raw = str(doc.get("min_danbyte") or "0").split(".")
        return tuple(int(x) if x.isdigit() else 0 for x in raw)

    if parts(pack) <= parts(owner):
        return []
    least = pack["min_danbyte"]
    return [f"{key}: {pid} needs Danbyte {least}: set min_danbyte to {least} or higher, or leave it out"]


class Validator:
    def __init__(self, repo: Repo, *, assets: bool = True):
        self.repo = repo
        self.assets = assets
        self.schema_dir = repo.danbyte / "schema"
        self.upstream_schema_dir = repo.root / "schema"

    # -- entries -----------------------------------------------------------
    def entry(self, e: Entry) -> Result:
        r = Result(e.rel)
        if e.error and e.data == {}:
            r.errors.append(e.error)
            return r
        v = schemas.validator(self.schema_dir, KIND_SCHEMAS[e.kind])
        r.errors += [f"schema: {x}" for x in schemas.messages(v, e.data)]
        if e.error:
            r.errors.append(e.error)
            return r
        stem = Path(e.rel).stem if e.kind != "rack-kit" else e.name
        if e.kind == "pluggable" and e.data.get("name") not in (None, stem):
            r.warnings.append(f"name {e.data.get('name')!r} differs from the file name {stem!r}")
        if e.kind == "cable" and e.data.get("name") not in (None, stem):
            r.warnings.append(f"name {e.data.get('name')!r} differs from the file name {stem!r}")
        if e.kind == "rack-kit" and e.data.get("name") not in (None, stem):
            r.warnings.append(f"name {e.data.get('name')!r} differs from its folder {stem!r}")

        merged = e.data
        if e.upstream is not None:
            if Path(e.upstream_rel).stem != stem:
                r.warnings.append(f"file name {stem!r} differs from its upstream {Path(e.upstream_rel).name!r}")
            for section, _name, msg in m.check(e.upstream, e.data):
                r.errors.append(f"{section}: {msg}")
            merged = m.merge(e.upstream, e.data, strict=False)
            if e.kind in ("device", "module"):
                r.errors += [f"merged (NetBox schema): {x}" for x in schemas.netbox_messages(
                    self.upstream_schema_dir, self.schema_dir, e.kind, m.strip_danbyte(merged))]
        if e.kind in ("device", "module"):
            self._danbyte_refs(merged, r)
            if e.kind == "module" and (merged.get("model3d") or {}).get("views"):
                r.errors.append("model3d.views: only a device type has views")
        if e.kind == "pluggable":
            self._pluggable(e.data, r)
        if e.kind == "cable" and not r.errors:
            self._cable(e, r)
        if self.assets:
            self._assets(e, merged, r)
        return r

    def _danbyte_refs(self, merged: dict, r: Result) -> None:
        bays = _names(merged, ("module-bays",))
        block = merged.get("model3d") if isinstance(merged.get("model3d"), dict) else {}
        renders = block.get("renders") if isinstance(block.get("renders"), dict) else {}
        for bay in (renders.get("modules") or {}):
            if str(bay) not in bays:
                r.errors.append(f"model3d.renders.modules: bay {bay!r} is not in module-bays")
        for led, spec in (block.get("leds") or {}).items():
            if not isinstance(spec, dict):
                continue
            globs = spec.get("bays") or []
            src = str(spec.get("source") or "")
            if src.startswith("modules.status:"):
                globs = [src.split(":", 1)[1].strip()]
            for gl in globs:
                if not any(fnmatch.fnmatchcase(b, gl) for b in bays):
                    r.warnings.append(f"model3d.leds.{led}: bays {gl!r} match no module bay")
        ids = [str(v.get("id")) for v in block.get("views") or [] if isinstance(v, dict)]
        for i in sorted({i for i in ids if ids.count(i) > 1}):
            r.errors.append(f"model3d.views: {i} is there twice")
        meta = merged.get("meta") if isinstance(merged.get("meta"), dict) else {}
        if meta.get("category") == "module" and not meta.get("module_kind"):
            r.warnings.append("meta: a module should say its module_kind")

    def _pluggable(self, data: dict, r: Result) -> None:
        cable = data.get("cable") if isinstance(data.get("cable"), dict) else {}
        parts = {str(p).rstrip("=").lower() for p in data.get("parts") or []}
        for part in (cable.get("min_bend_by_part") or {}):
            if str(part).rstrip("=").lower() not in parts:
                r.warnings.append(f"cable.min_bend_by_part: {part!r} is not one of parts")
        if cable.get("profile") == "zipcord" and "pitch_mm" in cable and "jacket_mm" in cable \
                and cable["pitch_mm"] < cable["jacket_mm"]:
            r.warnings.append("cable.pitch_mm: narrower than the jacket; Danbyte uses the jacket")
        if cable.get("profile") == "ribbon" and "pitch_mm" in cable and "jacket_mm" in cable \
                and cable["pitch_mm"] < cable["jacket_mm"]:
            r.errors.append("cable.pitch_mm: a ribbon's pitch can't be narrower than its jacket")

    def _cable(self, e: Entry, r: Result) -> None:
        for name in dict.fromkeys(x for x in ends_of(e.data, "plug").values() if x):
            try:
                kind = self.repo.find(f"pluggable/{e.vendor}/{name}").data.get("kind")
            except RepoError:
                r.errors.append(f"plug: no pluggable {e.vendor}/{name}")
                continue
            if kind not in ("plug", "cord"):
                r.errors.append(f"plug: {name} is a {kind}, not a plug")
        seen: set[str] = set()
        for p in e.data.get("parts") or []:
            n = str(p.get("part_number") or "").lower()
            if n and n in seen:
                r.errors.append(f"parts: {p['part_number']} is there twice")
            seen.add(n)
        if e.data.get("fiber_count") and not e.data["medium"].startswith(("mmf", "smf", "aoc")):
            r.errors.append(f"fiber_count: {e.data['medium']} has no fibres")
        if e.data.get("count") and e.data.get("profile") != "ribbon":
            r.errors.append("count: only a ribbon has one")

    # -- assets ------------------------------------------------------------
    def _file(self, rel: str | None, key: str, r: Result) -> Path | None:
        if not isinstance(rel, str):
            return None
        p = self.repo.asset(rel)
        if not p.is_file():
            r.errors.append(f"{key}: {rel} is missing (danbyte/{rel})")
            return None
        if g.is_lfs_pointer(p):
            r.notes.append(f"{key}: {rel} is a Git LFS pointer; run `git lfs pull` to check it")
            return None
        return p

    def _assets(self, e: Entry, merged: dict, r: Result) -> None:
        block = merged.get("model3d") if isinstance(merged.get("model3d"), dict) else None
        if not block:
            self._file(m.renders_of(merged).get("iso"), "renders.iso", r)
            return
        budget = _budget_of(e)
        views = [v for v in block.get("views") or [] if isinstance(v, dict)]
        plays = any(v.get("play") for v in views)
        full = self._file(block.get("file"), "model3d.file", r)
        far = self._file(block.get("far"), "model3d.far", r)
        reports = {}
        for key, path in (("model3d.file", full), ("model3d.far", far)):
            if path is None:
                continue
            rep = g.check(path, budget, far=(key == "model3d.far"),
                          animated=plays and key == "model3d.file",
                          needs_ao=e.kind != "pluggable" or key == "model3d.file")
            reports[key] = rep
            r.errors += [f"{key} ({path.name}): {p}" for p in rep.problems]
            r.warnings += [f"{key} ({path.name}): {p}" for p in rep.warnings]
        inside = self._file(block.get("inside"), "model3d.inside", r)
        if inside is not None:
            reports["model3d.inside"] = rep = g.check(inside, "inside")
            r.errors += [f"model3d.inside ({inside.name}): {p}" for p in rep.problems]
            r.warnings += [f"model3d.inside ({inside.name}): {p}" for p in rep.warnings]
        renders = block.get("renders") if isinstance(block.get("renders"), dict) else {}
        for face in ("front", "rear", "iso"):
            if face in renders:
                self._file(renders[face], f"model3d.renders.{face}", r)
        want = renders.get("model_sha256")
        if want and full is not None and g.sha256(full) != want:
            r.errors.append(f"model3d.renders.model_sha256 does not match {block.get('file')} "
                            "(re-render the photos or update the hash)")
        rep = reports.get("model3d.file")
        if rep is None:
            return
        if e.kind in ("device", "module"):
            self._names(merged, block, rep, reports.get("model3d.far"), r)
            self._views(views, block, rep, reports.get("model3d.inside"), r)
        elif e.kind == "pluggable":
            kind = e.data.get("kind")
            conn = str(e.data.get("connector") or "")
            if kind == "transceiver" and conn and f"port:{conn}" not in rep.names:
                r.warnings.append(f"model: a transceiver should have a port:{conn} empty for its cord")
            if kind in ("plug", "cord") and "cable" not in rep.names:
                r.warnings.append("model: a cord or plug should end in a `cable` empty")

    def _names(self, merged: dict, block: dict, rep: g.GlbReport, far: g.GlbReport | None,
               r: Result) -> None:
        bays = _names(merged, ("module-bays",))
        ports = _names(merged, PORT_SECTIONS)
        got_bays = rep.prefixed("bay")
        got_empty = rep.prefixed("empty")
        got_ports = rep.prefixed("port")
        covers = {n[len("port:"):] for n in rep.prefixed("cover") if n.startswith("port:")}
        led_ports = {_lane_port(n[len("port:"):], ports) for n in rep.prefixed("led")
                     if n.startswith("port:")}
        for label, found in (("bay:", got_bays), ("empty:", got_empty)):
            extra = sorted(found - bays)
            if extra:
                r.errors.append(f"model: {label} names not in module-bays: {', '.join(extra[:6])}")
        unseen = {str(b.get("name")) for b in merged.get("module-bays") or [] if b.get("internal")}
        lack = sorted(bays - got_bays - unseen)
        if lack:
            r.errors.append(f"model: module bays without a bay: anchor: {', '.join(lack[:6])}")
        if got_bays != got_empty:
            r.warnings.append("model: bay: and empty: names differ (every bay should have a cover)")
        for label, found in (("port:", got_ports), ("cover:port:", covers), ("led:port:", led_ports)):
            extra = sorted(found - ports)
            if extra:
                r.errors.append(f"model: {label} names not in the YAML's ports: {', '.join(extra[:6])}")
        missing = sorted(ports - got_ports)
        if missing:
            r.warnings.append(f"model: {len(missing)} YAML port(s) without a port: empty: {', '.join(missing[:4])}")
        leds = {n for n in rep.prefixed("led") if not n.startswith("port:")}
        bound = set((block.get("leds") or {}).keys())
        for k in sorted(bound - set(rep.prefixed("led")) - {"port:*"}):
            r.warnings.append(f"model3d.leds.{k}: no led:{k} mesh in the model")
        for k in sorted(leds - bound):
            r.warnings.append(f"model: led:{k} has no binding in model3d.leds (it stays off)")
        if far is not None and not far.lfs_pointer:
            for prefix in ("bay", "empty", "led"):
                a = {n for n in rep.prefixed(prefix) if not n.startswith("port:")}
                b = {n for n in far.prefixed(prefix) if not n.startswith("port:")}
                if a != b:
                    r.warnings.append(f"model3d.far: {prefix}: names differ from the full model")

    def _views(self, views: list[dict], block: dict, rep: g.GlbReport,
               inside: g.GlbReport | None, r: Result) -> None:
        """The views against the model's ``part:`` nodes (spec §15). What an
        animation moves and how it starts is checked by Danbyte's
        ``check_model_pack``."""
        parts = rep.prefixed("part")
        used: set[str] = set()
        for v in views:
            at = f"model3d.views.{v.get('id')}"
            known, axes = set(parts), set(rep.axes)
            if v.get("needs") == "inside":
                if not block.get("inside"):
                    r.errors.append(f"{at}: needs model3d.inside")
                    continue
                if inside is None:
                    continue
                known |= inside.prefixed("part")
                axes |= inside.axes
            moves = [m for m in v.get("move") or [] if isinstance(m, dict)]
            names = [str(m.get("part")) for m in moves]
            used |= set(names)
            look = str(v.get("look_at") or "")[len("part:"):]
            for name in dict.fromkeys([*names, look]):
                if name and name not in known:
                    r.errors.append(f"{at}: the model has no part:{name}")
            for name in sorted({n for n in names if names.count(n) > 1}):
                r.errors.append(f"{at}: part:{name} is in move twice")
            for m in moves:
                if ("turn" in m or "slide" in m) and m.get("part") in known - axes:
                    r.errors.append(f"{at}: part:{m['part']} has no axis empty")
            if v.get("play") and v["play"] not in rep.animations:
                r.errors.append(f"{at}: the model has no animation {v['play']!r}")
            if not v.get("camera") and f"view:{v.get('id')}" not in rep.names:
                r.errors.append(f"{at}: needs a camera, or an empty view:{v.get('id')}")
        for name in sorted(set(rep.animations) - {v.get("play") for v in views}):
            r.warnings.append(f"model: no view plays the animation {name!r}")
        if not any(v.get("play") for v in views):
            for name in sorted(parts - used):
                r.warnings.append(f"model: no view moves part:{name}")

    # -- packs, bases, stray assets ----------------------------------------
    def pack(self, path: Path, data: dict | None, err: str | None) -> Result:
        r = Result(self.repo.rel(path))
        if err:
            r.errors.append(err)
            return r
        v = schemas.validator(self.schema_dir, "pack.schema.json")
        r.errors += [f"schema: {x}" for x in schemas.messages(v, data)]
        if data.get("id") not in (None, path.parent.name):
            r.errors.append(f"id {data.get('id')!r} differs from its folder {path.parent.name!r}")
        for kind, refs in (data.get("types") or {}).items():
            if kind not in KIND_DIRS or not isinstance(refs, list):
                continue
            for ref in refs:
                if isinstance(ref, str) and not self.repo.entry_path(kind, ref).is_file():
                    r.errors.append(f"types.{kind}: {ref} is not in danbyte/{KIND_DIRS[kind]}/")
        packs = {p.parent.name: (d or {}) for p, d, _e in self.repo.packs()}
        for need in data.get("requires") or []:
            r.errors += _too_new("requires", str(need), packs.get(str(need)) or {}, data)
        if data.get("port_parts"):
            try:
                have = {str(p.get("name")) for p in pp.parts_of(pp.load_index(pp.index_path(self.repo.danbyte)))}
            except Exception:  # reported by port_parts()
                have = set()
            for name in data.get("port_parts") or []:
                if str(name) not in have:
                    r.errors.append(f"port_parts: {name} is not in danbyte/{pp.INDEX}")
        r.errors += self._modules_out_of_reach(path.parent.name, data)
        return r

    def _modules_out_of_reach(self, pid: str, data: dict) -> list[str]:
        """Modules the pack's devices show that neither the pack nor a pack it
        requires carries: Danbyte refuses such a pack on an empty tenant."""
        packs = {p.parent.name: (d or {}) for p, d, _e in self.repo.packs()}
        packs[pid] = data
        reach, todo = set(), [pid]
        while todo:
            one = todo.pop()
            if one not in reach:
                reach.add(one)
                todo += [str(x) for x in (packs.get(one) or {}).get("requires") or []]
        where: dict[str, set[str]] = {}
        for one, doc in packs.items():
            for ref in ((doc.get("types") or {}).get("module") or []):
                for name in self._module_names(str(ref)):
                    where.setdefault(name, set()).add(one)
        out = []
        for ref in ((data.get("types") or {}).get("device") or []):
            try:
                entry = self.repo.find(str(ref), ("device",))
                block = entry.merged(strict=False).get("model3d") or {}
            except Exception:  # reported with the entry
                continue
            shown = ((block.get("renders") or {}).get("modules") or {}).values()
            for name in sorted({str(x) for x in shown if x}):
                if name in where and not where[name] & reach:
                    out.append(f"{ref} shows module {name}, which is in "
                               f"{', '.join(sorted(where[name]))}: require it")
                elif name not in where:
                    out.append(f"{ref} shows module {name}, which no pack carries")
        return out

    def _module_names(self, ref: str) -> set[str]:
        try:
            doc = self.repo.find(ref, ("module",)).merged(strict=False)
        except Exception:  # reported with the entry
            return set()
        return {str(doc[k]) for k in ("part_number", "model") if doc.get(k)}

    def port_parts(self) -> Result:
        """``danbyte/port-parts/index.yaml`` and its models."""
        path = pp.index_path(self.repo.danbyte)
        r = Result(self.repo.rel(path) if path.is_file() else f"danbyte/{pp.INDEX}")
        try:
            doc = pp.load_index(path)
        except Exception as exc:  # yaml errors carry the line
            r.errors.append(f"not valid YAML: {exc}")
            return r
        if not doc:
            if (self.repo.danbyte / pp.FOLDER).is_dir():
                r.errors.append("danbyte/port-parts/ has no index.yaml")
            return r
        v = schemas.validator(self.schema_dir, pp.SCHEMA)
        r.errors += [f"schema: {x}" for x in schemas.messages(v, doc)]
        if self.assets:
            errors, warnings = pp.problems(doc, self.repo.danbyte)
            r.errors += errors
            r.warnings += warnings
        return r

    def bundle(self, path: Path, data: dict | None, err: str | None) -> Result:
        r = Result(self.repo.rel(path))
        if err:
            r.errors.append(err)
            return r
        v = schemas.validator(self.schema_dir, "bundle.schema.json")
        r.errors += [f"schema: {x}" for x in schemas.messages(v, data)]
        if data.get("id") not in (None, path.parent.name):
            r.errors.append(f"id {data.get('id')!r} differs from its folder {path.parent.name!r}")
        packs = {p.parent.name: (d or {}) for p, d, _e in self.repo.packs()}
        if path.parent.name in packs:
            r.errors.append(f"{path.parent.name} is also a pack: a bundle needs its own id")
        includes = [str(x) for x in data.get("includes") or [] if isinstance(x, str)]
        seen: list[str] = []
        for pid in includes:
            if pid not in packs:
                r.errors.append(f"includes: {pid} is not in danbyte/packs/")
                continue
            r.errors += _too_new("includes", pid, packs[pid], data)
            for need in packs[pid].get("requires") or []:
                if need not in includes:
                    r.errors.append(f"includes: {pid} requires {need}, which the bundle lacks")
                elif need not in seen:
                    r.errors.append(f"includes: {need} must come before {pid}, which requires it")
            seen.append(pid)
        return r

    def base(self, path: Path) -> Result:
        """A Danbyte-only NetBox base under ``danbyte/types-new/``."""
        rel = self.repo.rel(path)
        r = Result(rel)
        try:
            doc = m.load_file(path)
        except Exception as exc:
            r.errors.append(f"not valid YAML: {exc}")
            return r
        sub = rel[len(TYPES_NEW) + 1:]
        kind = "device" if sub.startswith("device-types/") else "module" if sub.startswith("module-types/") else None
        if kind is None:
            r.errors.append("types-new holds device-types/ and module-types/ only")
            return r
        r.errors += [f"NetBox schema: {x}" for x in schemas.netbox_messages(
            self.upstream_schema_dir, self.schema_dir, kind, doc)]
        if (self.repo.root / sub).exists():
            r.warnings.append(f"upstream now has {sub}; point the overlay at it and drop this base")
        users = [e for e in self.repo.entries((kind,)) if e.upstream_rel == rel]
        if not users:
            r.warnings.append("no overlay uses this base")
        return r

    # -- selection ---------------------------------------------------------
    def select(self, paths: list[str]) -> tuple[list[Entry], list[Path], list[Path], bool]:
        """Entries, packs and bases to check for ``paths`` (repository files,
        changed or given). Returns ``(entries, packs, bases, everything)``."""
        repo = self.repo
        rels = set()
        for p in paths:
            pp = Path(p)
            if not pp.is_absolute():
                pp = (Path.cwd() / pp) if (Path.cwd() / pp).exists() else (repo.root / pp)
            try:
                rels.add(repo.rel(pp))
            except ValueError:
                continue
        kinds = {rel: repo.classify(rel) for rel in rels}
        if any(k in ("schema", "tools") for k in kinds.values()):
            return [], [], [], True
        all_entries = None
        entries: dict[str, Entry] = {}
        packs, bases = [], []
        for rel, kind in kinds.items():
            path = repo.root / rel
            if kind in KIND_DIRS:
                if path.is_file():
                    e = repo.load_entry(kind, path)
                    entries[e.rel] = e
            elif kind == "pack":
                if path.is_file():
                    packs.append(path)
            elif kind == "bundle":
                if path.is_file():
                    self._bundles.append(path)
            elif kind == "port-parts":
                self._port_parts = True
                # The packs that ship them name them.
                packs += [p for p, d, _e in repo.packs() if (d or {}).get("port_parts")]
            elif kind in ("types-new", "upstream", "asset"):
                if kind == "types-new" and path.is_file() and path.suffix in (".yaml", ".yml"):
                    bases.append(path)
                if all_entries is None:
                    all_entries = list(repo.entries())
                for e in all_entries:
                    if kind in ("types-new", "upstream") and e.upstream_rel == rel:
                        entries[e.rel] = e
                    if kind == "asset" and rel[len("danbyte/"):] in _asset_refs(e.data):
                        entries[e.rel] = e
        return list(entries.values()), list(dict.fromkeys(packs)), bases, False

    def run(self, paths: list[str] | None = None) -> list[Result]:
        everything = not paths
        entries, packs, bases = [], [], []
        self._bundles: list[Path] = []
        self._port_parts = False
        if paths:
            entries, packs, bases, everything = self.select(paths)
        if everything:
            entries = list(self.repo.entries())
            packs = [p for p, _, _ in self.repo.packs()]
            bases = sorted((self.repo.root / TYPES_NEW).rglob("*.y*ml")) if (self.repo.root / TYPES_NEW).is_dir() else []
        out = [self.entry(e) for e in entries]
        pk = {p: (d, err) for p, d, err in self.repo.packs()}
        out += [self.pack(p, *pk.get(p, (None, "missing"))) for p in packs]
        bd = {p: (d, err) for p, d, err in self.repo.bundles()}
        bundles = list(bd) if everything else self._bundles
        out += [self.bundle(p, *bd.get(p, (None, "missing"))) for p in bundles]
        out += [self.base(b) for b in bases]
        if everything or self._port_parts:
            r = self.port_parts()
            if r.errors or r.warnings or (self.repo.danbyte / pp.INDEX).is_file():
                out.append(r)
        return out


def _asset_refs(data: dict) -> set[str]:
    block = data.get("model3d") if isinstance(data.get("model3d"), dict) else {}
    out = {block.get("file"), block.get("far"), block.get("inside")}
    renders = m.renders_of(data)
    out |= {renders.get(k) for k in ("front", "rear", "iso")}
    return {x for x in out if isinstance(x, str)}


def changed_files(repo: Repo, base: str) -> list[str]:
    """Files changed between ``base`` and the working tree (committed or not)."""
    cmd = ["git", "-C", str(repo.root), "diff", "--name-only", f"{base}...HEAD"]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.split()
    local = subprocess.run(["git", "-C", str(repo.root), "diff", "--name-only", "HEAD"],
                           check=True, capture_output=True, text=True).stdout.split()
    return sorted(set(out) | set(local))
