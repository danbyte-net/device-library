"""``danbyte-lib split-pack``: turn an edit-in-place model pack into overlays.

Today's packs ship upstream NetBox YAML edited in place (``model3d:`` added,
bays given ``modules:``, ports added with a ``# Danbyte overlay: …`` comment),
plus ``accessory-types/``, ``cable-types/``, ``rack-kits/``, ``rack-types/`` and ``models/``.
This diffs every type against its upstream file and writes:

- ``danbyte/overlays/`` and ``danbyte/module-overlays/``: what the pack adds or
  changes, patched by name; each addition's ``why`` comes from the ``# danbyte:``
  or ``# Danbyte overlay:`` comment above it (an unmarked addition right after
  a marked one shares its comment), else from ``--rules``, else a placeholder
  that names the pack;
- ``danbyte/types-new/``: the NetBox part of a type upstream doesn't have,
  with an overlay on top of it;
- ``danbyte/pluggables/``, ``danbyte/racks/``: the pack's accessories and racks;
- ``danbyte/assets/``: the pack's ``models/`` files;
- ``danbyte/port-parts/``: the pack's port parts, each ``.glb`` checked
  against its sha256 and its index entry updated by name;
- ``danbyte/packs/<id>/pack.yaml``.

Each overlay is checked by merging it back: the result must equal the pack's
file (``meta`` aside, ``models/`` read as ``assets/``). The source folder is
only read.
"""
from __future__ import annotations

import fnmatch
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import merge as m
from . import port_parts as pp
from . import yamlio
from .repo import Repo, slugify

COMMENT = re.compile(r"^\s*#\s*danbyte(?:\s+overlay)?\s*:\s*(.+?)\s*$", re.I)
TOP_KEY = re.compile(r"^([A-Za-z0-9_-]+)\s*:")
ITEM = re.compile(r"^\s*-\s+(\{)?\s*name\s*:\s*(.+?)\s*$")
PACK_MODELS = "models/"
ASSETS = "assets/"


@dataclass
class Report:
    written: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    placeholder_whys: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def count(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1


# -- comments ---------------------------------------------------------------


def _scalar(text: str, flow: bool) -> str:
    if flow:
        text = re.split(r"[,}]", text, maxsplit=1)[0]
    try:
        v = m.load_yaml(text)
    except Exception:
        v = text
    return str(v).strip()


def comment_whys(text: str) -> tuple[dict[tuple[str, str], str], dict[str, str], list[str]]:
    """Reasons from ``# danbyte:`` / ``# Danbyte overlay:`` comments:
    ``({(section, name): why}, {top-level key: why}, header)``. A comment right
    above a list item belongs to that item; one above or just inside a
    top-level key (before any item) belongs to the key; comments before the
    first key are the file's header. Plain comment lines right after a marked
    one go on with it, and several marked ones above one entry are joined."""
    whys: dict[tuple[str, str], str] = {}
    key_whys: dict[str, str] = {}
    header: list[str] = []
    section, pending, seen_key, goes_on = None, None, False, False
    for line in text.splitlines():
        c = COMMENT.match(line)
        if c:
            if not seen_key:
                header.append(c.group(1))
            else:
                pending = f"{pending.rstrip('.;')}; {c.group(1)}" if pending else c.group(1)
                goes_on = True
            continue
        bare = line.strip()
        if goes_on and bare.startswith("#") and bare.strip("# ") \
                and not bare.startswith("# comments:"):   # upstream's own note
            pending += " " + bare.lstrip("#").strip()
            continue
        goes_on = False
        if not bare or bare.startswith("#") or bare == "---":
            continue
        k = TOP_KEY.match(line)
        if k:
            section, seen_key = k.group(1), True
            if pending:
                key_whys.setdefault(section, pending)
            pending = None
            continue
        it = ITEM.match(line)
        if it and section:
            if pending:
                whys[(section, _scalar(it.group(2), bool(it.group(1))))] = pending
            pending = None
            continue
        if pending and section:
            key_whys.setdefault(section, pending)
        pending = None
    return whys, key_whys, header


def module_slug(model: str) -> str:
    """A module type's model as upstream's tests spell its file name
    (tests/device_types.py, ModuleType._slugify_model)."""
    out = model.casefold()
    for old, new in ((" ", "-"), ("sfp+", "sfpp"), ("poe+", "poep"), ("-+", "-plus"),
                     ("+", "-plus-"), ("_", "-"), ("&", "-and-"), ("!", ""), ("/", "-"),
                     (",", ""), ("'", ""), ("*", "-")):
        out = out.replace(old, new)
    return out[:-1] if out.endswith("-") else out


def comment_blocks(text: str) -> list[str]:
    """Every run of ``# danbyte:`` comment lines, joined."""
    out, cur = [], []
    for line in text.splitlines():
        c = COMMENT.match(line)
        stripped = line.strip()
        if c:
            cur.append(c.group(1))
        elif cur and stripped.startswith("#"):
            cur.append(stripped.lstrip("#").strip())
        else:
            if cur:
                out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return out


def _named(blocks: list[str], name: str) -> str | None:
    """The comment that names a removed item in quotes: the pack's reason
    for leaving it out, written anywhere in the file."""
    for b in blocks:
        if f"'{name}'" in b or f'"{name}"' in b:
            return b if len(b) <= 1000 else b[:999].rsplit(" ", 1)[0] + "…"
    return None


# -- rules ------------------------------------------------------------------


def _rules_doc(path: Path | None):
    return (m.load_file(path) or []) if path is not None else []


def load_rules(path: Path | None) -> list[dict]:
    """The ``{match, meta, why, pack}`` rules: the file's list, or its
    ``rules:`` when it also defines ``packs:``."""
    doc = _rules_doc(path)
    rules = doc.get("rules") or [] if isinstance(doc, dict) else doc
    if not isinstance(rules, list):
        raise ValueError(f"{path}: a list of {{match, meta, why, pack}} rules")
    return rules


def load_pack_defs(path: Path | None) -> dict[str, dict]:
    """``packs:`` of a rules file - ``{id: {name, description, requires,
    min_danbyte}}`` - the library packs one source folder is split into.
    Empty: one pack, named as the source."""
    doc = _rules_doc(path)
    defs = doc.get("packs") or {} if isinstance(doc, dict) else {}
    if not isinstance(defs, dict):
        raise ValueError(f"{path}: packs: a mapping of pack id to {{name, requires}}")
    return {str(k): (v or {}) for k, v in defs.items()}


def packs_for(rules: list[dict], key: str) -> list[str]:
    """The packs an entry (``<kind>/<Vendor>/<NAME>``) goes into: the
    ``pack`` (an id or a list) of the last rule that fits and names one."""
    out: list[str] = []
    for rule in rules:
        if rule.get("pack") and fnmatch.fnmatchcase(key, str(rule.get("match", ""))):
            got = rule["pack"]
            out = [str(x) for x in (got if isinstance(got, list) else [got])]
    return out


def rules_for(rules: list[dict], key: str) -> tuple[dict, dict]:
    """Merged ``meta`` and ``why`` of every rule whose ``match`` glob fits
    ``key`` (``<kind>/<Vendor>/<NAME>``)."""
    meta, why = {}, {}
    for rule in rules:
        if fnmatch.fnmatchcase(key, str(rule.get("match", ""))):
            meta.update(rule.get("meta") or {})
            why.update(rule.get("why") or {})
    return meta, why


def rule_why(why: dict, section: str, name: str) -> str | None:
    for pattern, text in why.items():
        if fnmatch.fnmatchcase(f"{section}/{name}", pattern):
            return text
    return None


def rule_key_why(why: dict, key: str) -> str | None:
    """A rule's reason for a top-level key (a pattern without ``/``)."""
    for pattern, text in why.items():
        if "/" not in pattern and fnmatch.fnmatchcase(key, pattern):
            return text
    return None


def guess_module_kind(model: str) -> str | None:
    s = model.upper()
    if "STACK-KIT" in s:
        return "stack-kit"
    if s.startswith(("PWR", "PSU")) or "-PWR-" in s:
        return "psu"
    if "FAN" in s:
        return "fan"
    if "-NM-" in s:
        return "network-module"
    if "-SUP-" in s:
        return "supervisor"
    if "-LC-" in s:
        return "line-card"
    return None


# -- the diff ---------------------------------------------------------------


class Unconvertible(ValueError):
    pass


def diff_section(section: str, up: list, doc: list, *, why_of) -> dict:
    """The component mapping that turns ``up`` into ``doc`` (see merge rule 3).
    ``why_of(section, name, action, inherited)`` returns ``why`` text."""
    up = up or []
    doc = doc or []
    upn = [str(i.get("name")) for i in up]
    docn = [str(i.get("name")) for i in doc]
    for label, names in (("upstream", upn), ("pack", docn)):
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise Unconvertible(f"{section}: duplicate names in the {label} file: {', '.join(dup)}")
    common_up = [n for n in upn if n in docn]
    common_doc = [n for n in docn if n in upn]
    if common_up != common_doc:
        raise Unconvertible(f"{section}: the pack reorders upstream components")
    out: dict = {}
    removes = [n for n in upn if n not in docn]
    if removes:
        def successor(n):
            # A removal's comment sits where the item was: above the next one kept.
            for later in upn[upn.index(n) + 1:]:
                if later in docn:
                    return later
            return None
        out["remove"] = [{"name": n, "why": why_of(section, n, "remove", None, successor(n))}
                         for n in removes]
    for item in doc:
        name = str(item.get("name"))
        if name not in upn:
            continue
        u = up[upn.index(name)]
        # A field the pack leaves out is cleared: a text field to "", others
        # can't be (no such value in NetBox) and stay a problem.
        gone = [k for k in u if k not in item]
        hard = [k for k in gone if not isinstance(u[k], str)]
        if hard:
            raise Unconvertible(f"{section}: {name}: the pack drops {', '.join(hard)}")
        item = {**item, **{k: "" for k in gone}}
        fields = {k: v for k, v in item.items() if k != "name" and u.get(k) != v}
        if fields:
            w = why_of(section, name, "change", None, None)
            if w:
                fields["why"] = w
            out[name] = fields
    adds = []
    last_why = None
    for i, item in enumerate(doc):
        name = str(item.get("name"))
        if name in upn:
            last_why = None
            continue
        entry = dict(item)
        w = why_of(section, name, "add", last_why, None)
        entry["why"] = w
        last_why = w
        tail = all(str(x.get("name")) not in upn for x in doc[i:])
        if not tail:
            if i > 0:
                entry["after"] = docn[i - 1]
            else:
                # The first one upstream has: the one right below may be
                # an addition too, and is not there yet when this is placed.
                entry["before"] = next(n for n in docn[1:] if n in upn)
        adds.append(entry)
    if adds:
        out["add"] = adds
    return out


def diff(up: dict, doc: dict, *, why_of) -> dict:
    """The overlay body (without ``upstream``) that turns ``up`` into ``doc``."""
    out: dict = {}
    gone = [k for k in up if k not in doc]
    # A component list the pack leaves out is every upstream item removed,
    # each with its reason; other keys are dropped whole.
    lists = [k for k in gone if k in m.COMPONENT_KEYS]
    gone = [k for k in gone if k not in m.COMPONENT_KEYS]
    if gone:
        out["drop"] = [{"key": k, "why": why_of("drop", k, "remove", None, None)} for k in gone]
    for key in lists:
        sec = diff_section(key, up.get(key), [], why_of=why_of)
        if sec:
            out[key] = sec
    for key, value in doc.items():
        if key in m.COMPONENT_KEYS:
            if not isinstance(value, list):
                raise Unconvertible(f"{key}: not a list")
            sec = diff_section(key, up.get(key), value, why_of=why_of)
            if sec:
                out[key] = sec
        elif key not in up or up[key] != value:
            out[key] = value
    return out


_SLUGS: dict = {}


def _upstream_by_slug(repo: Repo, sub: str, doc: dict) -> str | None:
    """The upstream file of a type whose slug this one has, else None."""
    slug = str(doc.get("slug") or "").strip() if isinstance(doc, dict) else ""
    if not slug:
        return None
    key = (str(repo.root), sub)
    if key not in _SLUGS:
        index = {}
        for f in sorted((repo.root / sub).glob("*/*.y*ml")):
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("slug:"):
                    index.setdefault(line.split(":", 1)[1].strip().strip("'\""), f.relative_to(repo.root).as_posix())
                    break
        _SLUGS[key] = index
    return _SLUGS[key].get(slug)


def _base_name(kind: str, src: Path, doc: dict) -> str:
    """The file name of a type's base in ``types-new``. A module type is named
    as the upstream library names it: its part number, else its model as a
    slug."""
    if kind != "module":
        return src.name
    pn = str(doc.get("part_number") or "").strip()
    return (pn if pn and "/" not in pn
            else module_slug(str(doc.get("model") or src.stem))) + src.suffix


_MODELS: dict[str, dict[tuple[str, str], str]] = {}


def _upstream_by_model(repo: Repo, doc: dict) -> str | None:
    """The upstream file of a module type with this one's maker and model,
    else None. Module types have no slug, and upstream names a file after the
    model where a pack uses the part number."""
    maker, model = (str(doc.get(k) or "").strip() for k in ("manufacturer", "model"))
    if not maker or not model:
        return None
    key = str(repo.root)
    if key not in _MODELS:
        index = {}
        for f in sorted((repo.root / "module-types").glob("*/*.y*ml")):
            got = {}
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                k, sep, v = line.partition(":")
                if sep and k in ("manufacturer", "model"):
                    got[k] = v.strip().strip("'\"")
                if len(got) == 2:
                    index.setdefault((got["manufacturer"], got["model"]), f.relative_to(repo.root).as_posix())
                    break
        _MODELS[key] = index
    return _MODELS[key].get((maker, model))


def port_mappings(doc: dict) -> dict:
    """Front ports in the upstream library's current form: a front port
    carries ``positions``, and its link to a rear port is a ``port-mappings``
    row, not ``rear_port`` / ``rear_port_position`` on the port itself (the
    older form a pack may still write). A document already in the current
    form comes back unchanged."""
    fronts = doc.get("front-ports")
    if not isinstance(fronts, list) or not any(
            isinstance(f, dict) and "rear_port" in f for f in fronts):
        return doc
    out = dict(doc)
    maps = list(doc.get("port-mappings") or [])
    new_fronts = []
    for f in fronts:
        if not isinstance(f, dict) or "rear_port" not in f:
            new_fronts.append(f)
            continue
        f = dict(f)
        rear = str(f.pop("rear_port"))
        rear_pos = int(f.pop("rear_port_position", 1) or 1)
        f.setdefault("positions", 1)
        maps.append({"front_port": str(f["name"]), "front_port_position": 1,
                     "rear_port": rear, "rear_port_position": rear_pos})
        new_fronts.append(f)
    out["front-ports"] = new_fronts
    out["port-mappings"] = maps
    return out


def unpowered(doc: dict, kind: str = "device") -> dict:
    """A passive device (front or rear ports, nothing that takes or gives
    power) marked ``is_powered: false``, as the upstream library requires of
    every device type without a power source. A module type has no such
    field (a patch panel insert is passive by its ports alone)."""
    if kind != "device" or "is_powered" in doc or doc.get("power-ports") or doc.get("power-outlets"):
        return doc
    if not (doc.get("front-ports") or doc.get("rear-ports")):
        return doc
    return {**doc, "is_powered": False}


#: Danbyte's panel connector types (extension types, common.schema.json)
#: as NetBox spells the connector: a Danbyte-only type's NetBox base keeps
#: NetBox's, and its overlay sets Danbyte's.
NETBOX_PORT_TYPES = {"lc-duplex": "lc", "lc-apc-duplex": "lc-apc", "sc-duplex": "sc",
                     "mpo-8": "mpo", "mpo-12": "mpo", "mpo-16": "mpo", "mpo-24": "mpo"}


#: Danbyte's interface types (extension types) as NetBox can hold them.
NETBOX_INTERFACE_TYPES = {"dell-stacking": "other"}


def netbox_port_types(doc: dict) -> dict:
    """``doc`` with front and rear port types NetBox doesn't list mapped to
    the NetBox type of the same connector, and Danbyte's interface types to
    ``other``."""
    out = dict(doc)
    items = doc.get("interfaces")
    if isinstance(items, list):
        out["interfaces"] = [{**i, "type": NETBOX_INTERFACE_TYPES[i["type"]]}
                             if isinstance(i, dict) and i.get("type") in NETBOX_INTERFACE_TYPES else i
                             for i in items]
    for section in ("front-ports", "rear-ports"):
        items = doc.get(section)
        if isinstance(items, list):
            out[section] = [{**i, "type": NETBOX_PORT_TYPES[i["type"]]}
                            if isinstance(i, dict) and i.get("type") in NETBOX_PORT_TYPES else i
                            for i in items]
    return out


def normalise(doc: dict, kind: str = "device") -> dict:
    """A pack type as the merge should reproduce it: ``models/`` read as
    ``assets/``, front ports in the upstream library's current form, a
    passive device marked unpowered."""
    return unpowered(port_mappings(m.rewrite_paths(doc, PACK_MODELS, ASSETS)), kind)


def comparable(doc: dict) -> dict:
    """A document as two forms of the same type compare: no meta or overlay
    keys, an empty component list the same as none, an empty text field
    the same as none (that is how a left-out list or field merges back)."""
    out = {}
    for k, v in doc.items():
        if k in ("meta",) + m.OVERLAY_KEYS:
            continue
        if k in m.COMPONENT_KEYS and isinstance(v, list):
            if not v:
                continue
            v = [{f: x for f, x in i.items() if x != ""} if isinstance(i, dict) else i for i in v]
        out[k] = v
    return out


# -- the run ----------------------------------------------------------------

ORDER = ("format", "upstream", "meta", "drop")


def _ordered(overlay: dict) -> dict:
    first = {k: overlay[k] for k in ORDER if k in overlay}
    comps = {k: overlay[k] for k in overlay if k in m.COMPONENT_KEYS}
    danbyte = {k: overlay[k] for k in ("model3d", "rack_mount") if k in overlay}
    rest = {k: v for k, v in overlay.items() if k not in first and k not in comps and k not in danbyte}
    return {**first, **rest, **comps, **danbyte}


def _rewrite_pluggable(doc: dict) -> dict:
    """``models/`` read as ``assets/``: the model and, where it has them,
    the part's photos."""
    return m.rewrite_paths(dict(doc), PACK_MODELS, ASSETS)


def _write_if(path: Path, text: str, force: bool, report: Report, repo: Repo) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") != text and not force:
        report.problems.append(f"{repo.rel(path)} exists and differs; --force to overwrite")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def split_pack(repo: Repo, folder: Path, *, rules_path: Path | None = None,
               dry_run: bool = False, force: bool = False) -> Report:
    folder = Path(folder).resolve()
    report = Report()
    rules = load_rules(rules_path)
    manifest = m.load_file(folder / "pack.yaml") if (folder / "pack.yaml").is_file() else {}
    pack_id = str(manifest.get("id") or folder.name)
    version = str(manifest.get("version") or "")
    found: dict[str, dict[str, str]] = {"device": {}, "module": {}, "pluggable": {}, "cable": {},
                                         "rack-kit": {}, "rack-type": {}}
    dan = repo.danbyte

    def emit(path: Path, doc: dict, schema: str, comments=(), key_notes=None) -> None:
        text = "\n".join([yamlio.SCHEMA_LINE.format(rel=yamlio.schema_ref(path, dan, schema)),
                          *[f"# {c}" for c in comments]]) + "\n" + yamlio.dump(doc, key_notes)
        if dry_run or _write_if(path, text, force, report, repo):
            report.written.append(repo.rel(path) if path.is_relative_to(repo.root) else str(path))

    # device and module types
    for kind, sub, out_dir, schema in (
            ("device", "device-types", "overlays", "overlay.schema.json"),
            ("module", "module-types", "module-overlays", "module-overlay.schema.json")):
        for src in sorted((folder / sub).glob("*/*.y*ml")):
            vendor, stem = src.parent.name, src.stem
            key = f"{kind}/{vendor}/{stem}"
            text = src.read_text(encoding="utf-8")
            doc = m.load_yaml(text)
            whys, key_whys, header = comment_whys(text)
            meta, rule_whys = rules_for(rules, key)
            up_rel = f"{sub}/{vendor}/{src.name}"
            if not (repo.root / up_rel).is_file():
                # Upstream may file the same type under another name
                # (`HPE/5406R-zl2.yaml` for J9850A): the slug decides.
                # A module type has no slug: its maker and model decide, unless
                # the library already keeps its own base for it.
                if kind != "module":
                    up_rel = _upstream_by_slug(repo, sub, doc) or up_rel
                elif not (dan / "types-new" / sub / vendor / _base_name(kind, src, doc)).is_file():
                    up_rel = _upstream_by_model(repo, doc) or up_rel
            comments = []
            if not (repo.root / up_rel).is_file():
                base_name = _base_name(kind, src, doc)
                base_rel = f"danbyte/types-new/{sub}/{vendor}/{base_name}"
                base = unpowered(port_mappings(netbox_port_types(m.strip_danbyte(doc))), kind)
                base_text = "---\n" + yamlio.dump(base, flow=False, spacing=False)
                if not dry_run:
                    _write_if(repo.root / base_rel, base_text, force, report, repo)
                report.bases.append(base_rel)
                report.notes.append(f"{key}: not upstream ({up_rel}); NetBox part kept as {base_rel}")
                up_rel, up = base_rel, base
                comments.append("Danbyte-only hardware: the NetBox part is in the upstream: base, "
                                "for offering to NetBox later.")
            else:
                up = m.load_file(repo.root / up_rel)

            blocks = comment_blocks(text)

            def why_of(section, name, action, inherited, alt, _w=whys, _r=rule_whys, _k=key,
                       _b=blocks, _kw=key_whys):
                # Last for an addition: the comment above its whole section
                # (a section upstream doesn't have at all).
                w = _w.get((section, name)) or (inherited if action == "add" else None) \
                    or (_w.get((section, alt)) if action == "remove" and alt else None) \
                    or rule_why(_r, section, name) \
                    or (_named(_b, name) if action == "remove" else None) \
                    or (_kw.get(section) if action == "add" and section not in up else None)
                if w or action == "change":
                    return w
                report.placeholder_whys.append(f"{_k}: {section}/{name}")
                return f"Danbyte pack {pack_id} {version}: {action} (no reason recorded in the pack)"

            target = normalise(doc, kind)
            try:
                body = diff(up, target, why_of=why_of)
            except Unconvertible as exc:
                report.problems.append(f"{key}: not converted: {exc}")
                continue
            if kind == "module":
                meta = {"category": "module", **meta}
                if "module_kind" not in meta:
                    mk = guess_module_kind(str(doc.get("part_number") or doc.get("model") or stem))
                    if mk:
                        meta["module_kind"] = mk
            overlay = _ordered({"format": "danbyte-library/v1", "upstream": up_rel,
                                **({"meta": meta} if meta else {}), **body})
            back = m.merge(up, overlay)
            if comparable(back) != comparable(target):
                report.problems.append(f"{key}: the overlay does not merge back to the pack file")
                continue
            notes = {}
            for k in overlay:
                if k in m.COMPONENT_KEYS or k in ORDER:
                    continue
                w = key_whys.get(k) or rule_key_why(rule_whys, k)
                if w:
                    notes[k] = w
            if not comments:
                comments = [f"Pack note: {h}" for h in header]
            emit(dan / out_dir / vendor / f"{stem}.yaml", overlay, schema, comments, notes)
            found[kind][doc.get("part_number") or stem] = f"{vendor}/{stem}"
            found[kind].setdefault(stem, f"{vendor}/{stem}")
            report.count(kind)

    # pluggables (a pack's accessory-types)
    for src in sorted((folder / "accessory-types").glob("*/*.y*ml")):
        vendor, stem = src.parent.name, src.stem
        doc = m.load_file(src)
        meta, _ = rules_for(rules, f"pluggable/{vendor}/{stem}")
        meta = {"category": "pluggable", **meta}
        out = {"format": "danbyte-library/v1", "meta": meta, **_rewrite_pluggable(doc)}
        emit(dan / "pluggables" / vendor / f"{stem}.yaml", out, "pluggable.schema.json")
        found["pluggable"][str(doc.get("name") or stem)] = f"{vendor}/{stem}"
        report.count("pluggable")

    # cables (a pack's cable-types)
    for src in sorted((folder / "cable-types").glob("*/*.y*ml")):
        vendor, stem = src.parent.name, src.stem
        doc = m.load_file(src)
        meta, _ = rules_for(rules, f"cable/{vendor}/{stem}")
        meta = {"category": "cable", **(doc.get("meta") or {}), **meta}
        doc = {k: v for k, v in doc.items() if k != "meta"}
        out = {"format": "danbyte-library/v1", "meta": meta, **_rewrite_pluggable(doc)}
        emit(dan / "cables" / vendor / f"{stem}.yaml", out, "cable.schema.json")
        found["cable"][str(doc.get("name") or stem)] = f"{vendor}/{stem}"
        report.count("cable")

    # rack kits and rack types
    for src in sorted((folder / "rack-kits").glob("*/*/kit.yaml")):
        vendor, name = src.parent.parent.name, src.parent.name
        doc = m.load_file(src)
        meta, _ = rules_for(rules, f"rack-kit/{vendor}/{name}")
        out = {"format": "danbyte-library/v1", "meta": {"category": "rack-kit", **meta},
               **_rewrite_pluggable(doc)}
        emit(dan / "racks" / "kits" / vendor / name / "kit.yaml", out, "rack-kit.schema.json")
        found["rack-kit"][str(doc.get("name") or name)] = f"{vendor}/{name}"
        report.count("rack-kit")
    for src in sorted((folder / "rack-types").glob("*/*.y*ml")):
        vendor, stem = src.parent.name, src.stem
        doc = m.load_file(src)
        meta, _ = rules_for(rules, f"rack-type/{vendor}/{stem}")
        up_rel = f"rack-types/{vendor}/{src.name}"
        if (repo.root / up_rel).is_file():
            up = m.load_file(repo.root / up_rel)
            body = {k: v for k, v in _rewrite_pluggable(doc).items() if up.get(k) != v}
            out = {"format": "danbyte-library/v1", "upstream": up_rel,
                   "meta": {"category": "rack", **meta}, **body}
        else:
            out = {"format": "danbyte-library/v1", "meta": {"category": "rack", **meta},
                   **_rewrite_pluggable(doc)}
        emit(dan / "racks" / "types" / vendor / f"{stem}.yaml", out, "rack-type.schema.json")
        # pack.yaml may name it by model or by file name.
        found["rack-type"][str(doc.get("model") or stem)] = f"{vendor}/{stem}"
        found["rack-type"].setdefault(stem, f"{vendor}/{stem}")
        report.count("rack-type")

    # assets
    for src in sorted((folder / "models").rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(folder / "models").as_posix()
        dst = dan / "assets" / rel
        report.assets.append(f"danbyte/assets/{rel}")
        if dry_run:
            continue
        if dst.exists() and dst.read_bytes() != src.read_bytes() and not force:
            report.problems.append(f"danbyte/assets/{rel} exists and differs; --force to overwrite")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # close-up copies for the website (release/models/<Vendor>/<PART>.hq.glb)
    for src in sorted((folder / "release" / "models").rglob("*.hq.glb")):
        rel = src.relative_to(folder / "release" / "models").as_posix()
        dst = dan / "assets-hq" / rel
        report.assets.append(f"danbyte/assets-hq/{rel}")
        if dry_run:
            continue
        if dst.exists() and dst.read_bytes() != src.read_bytes() and not force:
            report.problems.append(f"danbyte/assets-hq/{rel} exists and differs; --force to overwrite")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # port parts: copied by name into the library's one set
    part_names = _port_parts(repo, folder, report, dry_run=dry_run, force=force)

    # pack.yaml
    listed = manifest.get("types") or {}
    types: dict[str, list[str]] = {}
    for old, kind in (("device", "device"), ("module", "module"), ("accessory", "pluggable"),
                      ("cable", "cable"),
                      ("rack-kit", "rack-kit"), ("rack_kit", "rack-kit"),
                      ("rack-type", "rack-type"), ("rack_type", "rack-type"), ("rack", "rack-type")):
        for name in listed.get(old) or []:
            ref = found[kind].get(str(name))
            if ref is None:
                report.problems.append(f"pack.yaml lists {old} {name}, which was not converted")
                continue
            types.setdefault(kind, [])
            if ref not in types[kind]:
                types[kind].append(ref)
    for kind, refs in found.items():
        for ref in sorted(set(refs.values())):
            if ref not in types.get(kind, []):
                report.notes.append(f"{kind} {ref} is in the pack folder but not in pack.yaml; added")
                types.setdefault(kind, []).append(ref)
    defs = load_pack_defs(rules_path)

    def pack_file(pid: str, name: str, its: dict[str, list[str]], extra: dict,
                  parts: list[str] = ()) -> None:
        pack = {"format": "danbyte-library/v1", "id": pid, "name": name, "version": version}
        for k in ("license", "author", "description", "blender", "spec"):
            value = extra.get(k, manifest.get(k)) if k == "description" else manifest.get(k)
            if value is not None:
                pack[k] = value
        least = extra.get("min_danbyte") or manifest.get("min_danbyte")
        if least:
            pack["min_danbyte"] = str(least)
        if extra.get("requires"):
            pack["requires"] = [str(x) for x in extra["requires"]]
        its = {k: sorted(v) for k, v in its.items() if v}
        if its:
            pack["types"] = its
        if parts:
            pack["port_parts"] = list(parts)
        emit(dan / "packs" / pid / "pack.yaml", pack, "pack.schema.json")

    if not defs:
        pack_file(pack_id, manifest.get("name") or pack_id, types, {}, part_names)
    else:
        # One source folder, several library packs: each entry goes where
        # the rules send it (an entry two packs share is listed by both).
        split: dict[str, dict[str, list[str]]] = {pid: {} for pid in defs}
        for kind, refs in types.items():
            for ref in refs:
                targets = packs_for(rules, f"{kind}/{ref}")
                if not targets:
                    report.problems.append(f"{kind} {ref}: no rule gives it a pack")
                for pid in targets:
                    if pid not in defs:
                        report.problems.append(f"{kind} {ref}: pack {pid} is not defined under packs:")
                        continue
                    split[pid].setdefault(kind, []).append(ref)
        for pid, extra in defs.items():
            for need in extra.get("requires") or []:
                # Defined here, or a library pack from another source folder.
                if str(need) not in defs and not (dan / "packs" / str(need) / "pack.yaml").is_file():
                    report.problems.append(f"pack {pid}: requires {need}, which is not defined")
            # A pack the rules mark `port_parts: true` ships the library's
            # port parts (every one, not just this source's).
            parts = _library_part_names(repo, part_names, dry_run) if extra.get("port_parts") else []
            if not any(split[pid].values()) and not parts:
                report.problems.append(f"pack {pid}: no entry goes into it")
                continue
            pack_file(pid, str(extra.get("name") or pid), split[pid], extra, parts)
    for extra in sorted(p.name for p in folder.iterdir()
                        if p.name not in ("pack.yaml", "device-types", "module-types", "accessory-types", "cable-types",
                                          "rack-kits", "rack-types", "models", pp.FOLDER)):
        report.notes.append(f"{extra}: only its models/*.hq.glb are copied" if extra == "release"
                            else f"{extra}: not part of the library layout; not copied")
    return report


def _port_parts(repo: Repo, folder: Path, report: Report, *, dry_run: bool, force: bool) -> list[str]:
    """Copy a pack's ``port-parts/`` into ``danbyte/port-parts/``: each part
    whose ``.glb`` is the index's sha256, its entry updated by name in the
    library's index (a part already there is replaced in place, a new one
    added). Answers the names copied, in the pack's order."""
    src = folder / pp.INDEX
    if not src.is_file():
        return []
    try:
        doc = pp.load_index(src)
    except Exception as exc:  # yaml errors carry the line
        report.problems.append(f"{pp.INDEX}: not readable: {exc}")
        return []
    dan = repo.danbyte
    incoming: list[dict] = []
    for part in pp.parts_of(doc):
        name = str(part.get("name") or "")
        rel = str(part.get("file") or "")
        path = folder / rel
        if not name or not rel.startswith(pp.FOLDER + "/") or not path.is_file():
            report.problems.append(f"port part {name or '?'}: {rel or 'no file'} is not in the pack")
            continue
        blob = path.read_bytes()
        got = pp.sha256(blob)
        if str(part.get("sha256") or "").lower() != got:
            report.problems.append(f"port part {name}: sha256 in the pack's index is not {rel}'s "
                                   f"({got}); not copied")
            continue
        dst = dan / rel
        report.assets.append(f"danbyte/{rel}")
        if not dry_run:
            if dst.exists() and dst.read_bytes() != blob and not force:
                report.problems.append(f"danbyte/{rel} exists and differs; --force to overwrite")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)
        incoming.append(dict(part))
        report.count("port-part")
    lib = pp.index_path(dan)
    try:
        current = pp.parts_of(pp.load_index(lib))
    except Exception as exc:
        report.problems.append(f"danbyte/{pp.INDEX}: not readable: {exc}; not updated")
        return [str(p["name"]) for p in incoming]
    parts, added, updated = pp.merge_parts(current, incoming)
    if added:
        report.notes.append(f"port parts added: {', '.join(added)}")
    if updated:
        report.notes.append(f"port parts updated: {', '.join(updated)}")
    text = pp.dump_index(parts, schema_ref=yamlio.schema_ref(lib, dan, pp.SCHEMA))
    if not dry_run:
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib.write_text(text, encoding="utf-8")
    report.written.append(repo.rel(lib) if not dry_run else f"danbyte/{pp.INDEX}")
    return [str(p["name"]) for p in incoming]


def _library_part_names(repo: Repo, copied: list[str], dry_run: bool) -> list[str]:
    """Every part in the library's index (with those just copied, which a
    dry run has not written)."""
    try:
        have = [str(p.get("name")) for p in pp.parts_of(pp.load_index(pp.index_path(repo.danbyte)))]
    except Exception:
        have = []
    return have + [n for n in copied if n not in have]
