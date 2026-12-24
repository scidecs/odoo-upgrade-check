#!/usr/bin/env python3
"""Rebuild scidecs_upgrade_check/data/catalogue.json from local Odoo Community sources.

    build_catalogue.py 18=<source>:<python> 19=<source>:<python> 20=<source>:<python>

The catalogue lists what one series has and the next does not: modules, models, fields, model methods, XML IDs,
Python names, JavaScript modules and asset bundles. Add-ons are parsed, never run; the framework's own public names
are listed by core_names.py with that series' Python. Only names are kept, no code.
"""
import ast
import csv
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict

SKIP_DIRS = {"tests", "static", "migrations", "upgrades", "i18n", "node_modules"}
MAGIC = {"id", "display_name", "create_uid", "create_date", "write_uid", "write_date"}


#: replacements worth naming. The build stops if the old name is still there or the new one does not exist.
HINTS = {
    "19": {
        "res.users.groups_id": "group_ids", "ir.ui.view.groups_id": "group_ids", "ir.ui.menu.groups_id": "group_ids",
        "ir.actions.server.groups_id": "group_ids", "ir.actions.report.groups_id": "group_ids", "ir.cron.groups_id": "group_ids",
        "ir.actions.act_window.groups_id": "group_ids", "res.groups.users": "user_ids", "res.groups.category_id": "privilege_id",
        "sale.order.line.tax_id": "tax_ids", "sale.order.line.product_uom": "product_uom_id",
        "purchase.order.line.taxes_id": "tax_ids", "purchase.order.line.product_uom": "product_uom_id",
        "stock.quant.package": "stock.package", "hr.contract": "hr.version", "hr.contract.history": "hr.version",
    },
    "20": {
        "ir.model.access": "ir.access", "ir.rule": "ir.access", "ir.attachment.datas": "raw",
        "purchase.order.line.product_uom_id": "uom_id", "stock.move.product_uom": "uom_id", "stock.quant.product_uom_id": "uom_id",
    },
}


def strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [s for e in node.elts for s in strings(e)]
    if isinstance(node, ast.BinOp):
        return strings(node.left) + strings(node.right)
    return []


def is_field(value):
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) \
        and isinstance(value.func.value, ast.Name) and value.func.value.id == "fields"


def read_series(root):
    root = pathlib.Path(root)
    modules, xmlids = {}, {}
    methods, python, js, bundles = defaultdict(set), {}, set(), set()
    own, parents, delegates, declared = defaultdict(set), defaultdict(set), defaultdict(set), set()
    for base in (root / "odoo/addons", root / "addons"):
        for path in sorted(base.iterdir()):
            if not (path / "__manifest__.py").exists():
                continue
            mod = path.name
            if mod.startswith("test_"):
                continue
            manifest = ast.literal_eval((path / "__manifest__.py").read_text(encoding="utf-8"))
            if not manifest.get("installable", True):
                continue
            modules[mod] = path
            bundles |= set(manifest.get("assets", {}))
            src = path / "static/src"
            for file in src.rglob("*.js") if src.exists() else ():
                name = "@%s/%s" % (mod, file.relative_to(src).with_suffix("").as_posix())
                js |= {name, name[:-6]} if name.endswith("/index") else {name}
            for file in path.rglob("*.py"):
                rel = file.relative_to(path)
                if SKIP_DIRS & set(rel.parts):
                    continue
                tree = ast.parse(file.read_text(encoding="utf-8"))
                dotted = ".".join((mod,) + rel.with_suffix("").parts)
                public = python.setdefault(dotted[:-9] if dotted.endswith(".__init__") else dotted, set())
                for st in tree.body:
                    if isinstance(st, (ast.ClassDef, ast.FunctionDef)):
                        public.add(st.name)
                    elif isinstance(st, ast.Assign):
                        public |= {t.id for t in st.targets if isinstance(t, ast.Name)}
                    elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                        public.add(st.target.id)
                    elif isinstance(st, (ast.ImportFrom, ast.Import)):
                        public |= {"=" + (a.asname or a.name) for a in st.names}
                for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                    name, inherit, inherits, flds = None, [], [], set()
                    for st in cls.body:
                        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                            target, value = st.targets[0].id, st.value
                        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                            target, value = st.target.id, st.value
                        else:
                            continue
                        if target == "_name":
                            name = (strings(value) or [None])[0]
                        elif target == "_inherit":
                            inherit = strings(value)
                        elif target == "_inherits" and isinstance(value, ast.Dict):
                            inherits = [s for k in value.keys for s in strings(k)]
                        elif is_field(value):
                            flds.add(target)
                            for kw in value.keywords:
                                if kw.arg == "delegate" and value.args:
                                    inherits += strings(value.args[0])
                    if not name and not inherit:
                        continue
                    defs = {st.name for st in cls.body if isinstance(st, ast.FunctionDef) and not st.name.startswith("__")}
                    if name:
                        declared.add(name)
                    for model in [name] if name else inherit[:1]:
                        own[model] |= flds
                        methods[model] |= defs
                        parents[model] |= set(inherit) - {model}
                        delegates[model] |= set(inherits)
            for file in manifest.get("data", []):
                p = path / file
                if not p.exists():
                    continue
                if p.suffix == ".csv":
                    if p.name.startswith("ir."):
                        continue
                    model = p.stem.split("-")[0]
                    with p.open(encoding="utf-8", newline="") as fh:
                        rows = [(r.get("id"), model, None) for r in csv.DictReader(fh)]
                elif p.suffix == ".xml":
                    rows = []
                    for el in ET.parse(p).iter():
                        if el.tag == "template" and el.get("id"):
                            rows.append((el.get("id"), "ir.ui.view", None))
                        elif el.tag == "menuitem" and el.get("id"):
                            rows.append((el.get("id"), "ir.ui.menu", None))
                        elif el.tag == "record" and el.get("id"):
                            rows.append((el.get("id"), el.get("model"), None))
                else:
                    continue
                for xid, model, _n in rows:
                    if not xid or model in ("ir.model.access", "ir.rule", "ir.access"):
                        continue
                    xmlids[xid if "." in xid else "%s.%s" % (mod, xid)] = model

    def closure(table):
        memo = {}

        def resolve(model, seen=()):
            if model in memo or model in seen:
                return memo.get(model, set())
            out = set(table.get(model, ()))
            # Fields also come through _inherits; methods do not.
            for p in parents.get(model, set()) | (delegates.get(model, set()) if table is own else set()):
                out |= resolve(p, seen + (model,))
            if not seen:
                memo[model] = out
            return out
        return {m: resolve(m) | resolve("base") for m in declared}

    def ancestors(model, seen=()):
        out = set()
        for p in parents.get(model, set()) - set(seen):
            out |= {p} | ancestors(p, seen + (model,))
        return out | ({"base"} - {model})
    return {"up": {m: ancestors(m) for m in declared}, "modules": set(modules), "models": declared, "fields": {m: f | MAGIC for m, f in closure(own).items()},
            "methods": closure(methods), "xmlids": xmlids, "python": python, "js": js, "bundles": bundles}


def core_names(spec, previous):
    source, python = spec
    with tempfile.TemporaryDirectory() as tmp:
        out, old = os.path.join(tmp, "new.json"), os.path.join(tmp, "old.json")
        with open(old, "w") as fh:
            json.dump(previous, fh)
        subprocess.run([python, str(pathlib.Path(__file__).resolve().parent / "core_names.py"), out, old], check=True, cwd=tmp,
                       env=dict(os.environ, PYTHONPATH=source, PYTHONDONTWRITEBYTECODE="1"))
        with open(out) as fh:
            return json.load(fh)


def python_gone(a, b):
    """{module: "*" when the file is gone, else the public names it lost}"""
    out = {}
    for mod, names in a["python"].items():
        if mod.split(".")[0] not in b["modules"]:
            continue  # the whole add-on is gone: reported once, as a removed module
        if mod not in b["python"]:
            out[mod] = "*"
            continue
        still = {n.lstrip("=") for n in b["python"][mod]}
        lost = sorted(n for n in names if not n.startswith(("=", "_")) and n not in still)
        if lost:
            out[mod] = lost
    return out


def main():
    src = {a[:2]: a[3:].rsplit(":", 1) for a in sys.argv[1:]}
    data, core, previous = {}, {}, {}
    for s in ("18", "19", "20"):
        data[s] = read_series(src[s][0])
        core[s] = previous = core_names(src[s], previous)
    out = {"standard_modules": sorted(set().union(*(d["modules"] for d in data.values()))), "removed": {}}
    for old, new in (("18", "19"), ("19", "20")):
        a, b = data[old], data[new]
        gone_models = a["models"] - b["models"]
        fields = {m: sorted(a["fields"][m] - b["fields"][m]) for m in sorted(a["models"] & b["models"])}
        base_methods = set(core[new]["BaseModel"])
        methods = {m: sorted(a["methods"][m] - b["methods"][m] - base_methods) for m in sorted(a["models"] & b["models"])}
        # Methods lost by a mixin are listed on the mixin only; "up" says where else to look and "keep" what a model still has.
        up, keep = {}, {}
        own_only = {}
        for m, gone in methods.items():
            via = sorted(x for x in a["up"][m] if methods.get(x))
            inherited = set().union(*(methods[x] for x in via)) if via else set()
            own_only[m] = sorted(set(gone) - inherited)
            if via:
                up[m] = [x for x in via if x != "base"]
            if inherited - set(gone):
                keep[m] = sorted(inherited - set(gone))
        lost = {}
        for mod, names in core[old].items():
            if mod != "BaseModel":
                gone = "*" if mod not in core[new] else sorted(set(names) - set(core[new][mod]))
                if gone:
                    lost[mod] = gone
        kinds = {"ir.ui.view": "views", "ir.ui.menu": "menus", "ir.actions.act_window": "actions",
                 "ir.actions.server": "actions", "ir.actions.report": "actions", "ir.actions.client": "actions",
                 "res.groups": "groups"}
        ids = defaultdict(lambda: defaultdict(list))
        for xid, model in a["xmlids"].items():
            mod, name = xid.split(".", 1)
            if xid not in b["xmlids"] and mod in b["modules"] and model in kinds:
                ids[mod][kinds[model]].append(name)
        out["removed"][new] = {
            "modules": sorted(a["modules"] - b["modules"]),
            "models": sorted(gone_models),
            "fields": {m: f for m, f in fields.items() if f},
            "methods": {m: f for m, f in own_only.items() if f},
            "up": {m: v for m, v in up.items() if v},
            "keep": keep,
            "core": lost,
            "python": python_gone(a, b),
            "js": sorted(n for n in a["js"] - b["js"] if n[1:].split("/")[0] in b["modules"]),
            "bundles": sorted(a["bundles"] - b["bundles"]),
            "xmlids": {m: sorted(n for names in k.values() for n in names) for m, k in sorted(ids.items())},
        }
    out["hints"] = HINTS
    for series, hints in HINTS.items():
        for name, new in hints.items():
            removed, model = out["removed"][series], name.rpartition(".")[0]
            if name in removed["models"]:
                assert new in data[series]["models"], (name, new)
            else:
                assert name.rpartition(".")[2] in removed["fields"][model] and new in data[series]["fields"][model], (name, new)
    dest = pathlib.Path(__file__).resolve().parent.parent / "scidecs_upgrade_check/data/catalogue.json"
    dest.write_text(json.dumps(out, separators=(",", ":"), sort_keys=True) + "\n")
    print("%d replacements checked" % sum(map(len, HINTS.values())))
    print("standard modules %d" % len(out["standard_modules"]))
    for s, r in out["removed"].items():
        print(s, "modules", len(r["modules"]), "models", len(r["models"]), "fields", sum(map(len, r["fields"].values())),
              "methods", sum(map(len, r["methods"].values())), "core", sum(map(len, r["core"].values())),
              "python", len(r["python"]), "js", len(r["js"]), "bundles", len(r["bundles"]),
              "xmlids", sum(map(len, r["xmlids"].values())))


if __name__ == "__main__":
    main()
