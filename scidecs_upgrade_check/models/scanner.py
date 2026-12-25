# -*- coding: utf-8 -*-
"""Static checks on module source code. Reads files, never imports or runs them, never touches the database.

The rules are data (``data/upgrade.check.rule.csv``) and so are the names each Odoo series dropped
(``data/catalogue.json``). This file only knows how to look for them.
"""
import ast
import csv
import functools
import io
import json
import os
import re
import warnings
from collections import defaultdict

from lxml import etree

SERIES = ("17", "18", "19", "20")
SKIP_DIRS = {"node_modules", "lib", "libs", "migrations", "upgrades", "i18n", "__pycache__", "doc", "docs"}
MAX_FILE = 2 * 1024 * 1024
MAX_PER_RULE_AND_FILE = 50
SEVERITY_RANK = {"breaks": 0, "review": 1}
XMLID_RE = re.compile(r"\b([a-z][a-z0-9_]*)\.([A-Za-z][A-Za-z0-9_]*)\b")
XPATH_FIELD_RE = re.compile(r"\bfield\s*\[\s*@name\s*=\s*['\"]([\w.]+)['\"]\s*\]")
JS_IMPORT_RE = re.compile(r"""(?:from|import|require\()\s*["'](@[\w\-]+/[\w\-./]+)["']""")
#: attributes that hold XML IDs, alone or inside an expression
XMLID_ATTRS = ("ref", "eval", "parent", "action", "groups", "t-call", "t-call-assets", "inherit_id", "context",
               "domain", "name", "t-att-groups")
DOMAIN_METHODS = {"search", "search_count", "search_read", "search_fetch", "_search", "filtered_domain", "_read_group",
                  "read_group"}
VALUE_METHODS = {"create", "write", "new", "update"}


@functools.lru_cache(maxsize=1)
def load_catalogue():
    with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "catalogue.json"), encoding="utf-8") as fh:
        return json.load(fh)


def literal_strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [s for e in node.elts for s in literal_strings(e)]
    return []


def read_manifest(path):
    """The manifest as a dict, without running it. ``None`` when it can't be read."""
    for name in ("__manifest__.py", "__openerp__.py"):
        file = os.path.join(path, name)
        if os.path.isfile(file):
            try:
                with open(file, encoding="utf-8") as fh:
                    value = ast.literal_eval(fh.read().strip())
            except (OSError, ValueError, SyntaxError, MemoryError, RecursionError):
                return None
            return value if isinstance(value, dict) else None
    return None


class Removed:
    """What disappears between ``source`` (excluded) and ``target`` (included)."""

    def __init__(self, source, target, custom_fields=(), custom_models=()):
        self.steps = [(s, load_catalogue()["removed"].get(s)) for s in SERIES if int(source) < int(s) <= int(target)]
        self.steps = [(s, r) for s, r in self.steps if r]
        self.custom_fields, self.custom_models = set(custom_fields), set(custom_models)
        self._xmlids = {}
        for series, removed in self.steps:
            for module, names in removed["xmlids"].items():
                for name in names:
                    self._xmlids.setdefault("%s.%s" % (module, name), series)
        self.hints = load_catalogue().get("hints", {})

    def _first(self, kind, name):
        for series, removed in self.steps:
            if name in removed[kind]:
                return series
        return None

    def module(self, name):
        return self._first("modules", name)

    def model(self, name):
        return None if name in self.custom_models else self._first("models", name)

    def bundle(self, name):
        return self._first("bundles", name)

    def js(self, name):
        return self._first("js", name[:-3] if name.endswith(".js") else name)

    def field(self, model, name):
        if (model, name) in self.custom_fields:
            return None
        for series, removed in self.steps:
            if name in removed["fields"].get(model, ()):
                return series
        return None

    def method(self, model, name):
        for series, removed in self.steps:
            for owner in [model] + removed["up"].get(model, []) + ["base"]:
                if name in removed["methods"].get(owner, ()):
                    if owner == model or name not in removed["keep"].get(model, ()):
                        return series
        return None

    def xmlid(self, value):
        return self._xmlids.get(value) or self.module(value.split(".")[0])

    def python(self, module, name=None):
        """Is ``from module import name`` (or ``import module``) gone?"""
        addon = module.startswith("odoo.addons.")
        key = module[len("odoo.addons."):] if addon else module
        for series, removed in self.steps:
            table = removed["python" if addon else "core"]
            if addon and key.split(".")[0] in removed["modules"]:
                return series
            lost = table.get(key)
            if lost == "*" or name and (name in (lost or ()) or table.get("%s.%s" % (key, name)) == "*"):
                return series
        return None

    def hint(self, series, name):
        """A checked replacement for a removed name, or an empty string."""
        for step in SERIES[::-1]:
            if int(step) >= int(series) and name in self.hints.get(step, {}):
                return self.hints[step][name]
        return ""


class ModuleScanner:
    """Collects findings for one module folder, or for loose code such as a server action."""

    def __init__(self, rules, removed):
        self.removed = removed
        self.rules = defaultdict(list)
        self.by_code = {}
        for rule in rules:
            self.rules[rule["matcher"]].append(rule)
            self.by_code[rule["code"]] = rule
        self.python_rules = {}
        for matcher in ("py_attr", "py_call", "py_def", "py_class_attr", "py_field_param", "py_import"):
            table = defaultdict(list)
            for rule in self.rules[matcher]:
                for name in rule["pattern"].split():
                    table[name].append(rule)
            self.python_rules[matcher] = table
        self.xpaths = []
        for rule in self.rules["xpath"] + self.rules["xpath_static"]:
            self.xpaths.append((rule, etree.XPath(rule["pattern"])))
        self.regexes = [(rule, re.compile(rule["pattern"])) for rule in self.rules["js_regex"]]
        self.attr_regexes = [(rule, re.compile(rule["pattern"])) for rule in self.rules["static_attr"]]
        self.findings = {}
        self.unread = []
        self.files = self.lines = 0
        self.module = ""
        self.own_fields, self.own_models, self.own_methods = set(), set(), set()

    # ---------------------------------------------------------------- collecting
    def add(self, rule, file, line, detail="", source=None, series=None):
        if isinstance(rule, str):
            rule = self.by_code.get(rule)
            if not rule:  # switched off by the administrator
                return
        excerpt = ""
        if source and line and line <= len(source):
            excerpt = source[line - 1].strip()[:200]
        finding = {"rule": rule["code"], "severity": rule["severity"], "file": file, "line": line or 0,
                   "name": rule["name"], "detail": detail or rule["name"], "excerpt": excerpt, "series": series or rule["series"] or "",
                   "hint": self.removed.hint(series, detail) if series else ""}
        # One problem on one line is reported once: the more serious rule wins, then the first one found.
        key = (file, line, finding["detail"].split(".")[-1])
        known = self.findings.get(key)
        if not known or SEVERITY_RANK[finding["severity"]] < SEVERITY_RANK[known["severity"]]:
            self.findings[key] = finding

    def result(self):
        counts, out = defaultdict(int), []
        for finding in sorted(self.findings.values(), key=lambda f: (f["file"], f["line"], f["rule"])):
            counts[finding["file"], finding["rule"]] += 1
            if counts[finding["file"], finding["rule"]] <= MAX_PER_RULE_AND_FILE:
                out.append(finding)
        return out

    # ---------------------------------------------------------------- module
    def scan_module(self, path, name):
        self.module = name
        files = []
        for root, dirs, names in os.walk(path):  # does not follow symbolic links to folders
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            files += [os.path.join(root, n) for n in sorted(names)]
        sources, trees = {}, {}
        for full in files:
            rel = os.path.relpath(full, path).replace(os.sep, "/")
            ext = os.path.splitext(rel)[1]
            if ext not in (".py", ".xml", ".js", ".csv") or ext == ".js" and rel.endswith(".min.js"):
                continue
            try:
                if os.path.getsize(full) > MAX_FILE:
                    self.unread.append((rel, "larger than 2 MB"))
                    continue
                with open(full, "rb") as fh:
                    raw = fh.read()
                text = raw.decode("utf-8-sig")
            except (OSError, UnicodeDecodeError) as err:
                self.unread.append((rel, type(err).__name__))
                continue
            sources[rel] = (ext, raw, text)
            self.files += 1
            self.lines += text.count("\n") + 1
            if ext == ".py":
                tree = self.parse_python(rel, text)
                if tree is not None:
                    trees[rel] = tree
                    self.collect_definitions(tree)
        self.scan_manifest(path, sources)
        for rel, tree in trees.items():
            if not rel.endswith(("__manifest__.py", "__openerp__.py")):
                PythonVisitor(self, rel, sources[rel][2].splitlines()).visit(tree)
        for rel, (ext, raw, text) in sources.items():
            if ext == ".xml":
                self.scan_xml(rel, raw, text)
            elif ext == ".js":
                self.scan_js(rel, text)
            elif ext == ".csv":
                self.scan_csv(rel, text)
        return self.result()

    def parse_python(self, rel, text):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # invalid escapes in customer code are not ours to log
                return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as err:
            self.unread.append((rel, "line %s: %s" % (getattr(err, "lineno", "?"), getattr(err, "msg", type(err).__name__))))
            return None

    def collect_definitions(self, tree):
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            name, inherit = class_models(cls)
            owner = name or (inherit[0] if inherit else None)
            if not owner:
                continue
            if name and name not in inherit:
                self.own_models.add(name)
            for st in cls.body:
                target = assigned_name(st)
                if target and isinstance(st.value, ast.Call):
                    self.own_fields.add((owner, target))
                elif isinstance(st, ast.FunctionDef):
                    self.own_methods.add((owner, st.name))

    def field_gone(self, model, name):
        return None if (model, name) in self.own_fields else self.removed.field(model, name)

    def model_gone(self, name):
        return None if name in self.own_models else self.removed.model(name)

    def xmlid_gone(self, value):
        return None if value.split(".")[0] == self.module else self.removed.xmlid(value)

    # ---------------------------------------------------------------- manifest and CSV
    def scan_manifest(self, path, sources):
        manifest = read_manifest(path)
        if manifest is None:
            if not any(file == "__manifest__.py" for file, _reason in self.unread):
                self.unread.append(("__manifest__.py", "not a readable manifest"))
            return
        file = "__manifest__.py" if "__manifest__.py" in sources else "__openerp__.py"
        source = sources.get(file, ("", b"", ""))[2].splitlines()

        def line_of(value):
            return next((i for i, text in enumerate(source, 1) if value in text), 0)
        for dep in manifest.get("depends") or []:
            series = self.removed.module(dep)
            if series:
                self.add("GONE-MODULE", file, line_of(dep), dep, source, series)
        assets = manifest.get("assets")
        for bundle, paths in (assets.items() if isinstance(assets, dict) else ()):
            series = self.removed.bundle(bundle)
            if series:
                self.add("GONE-BUNDLE", file, line_of(bundle), bundle, source, series)
            for entry in paths if isinstance(paths, (list, tuple)) else ():
                for text in entry if isinstance(entry, (list, tuple)) else (entry,):
                    parts = str(text).strip("/").split("/static/src/")
                    if len(parts) == 2 and text.endswith(".js"):
                        name = "@%s/%s" % (parts[0], parts[1][:-3])
                        if self.removed.js(name):
                            self.add("GONE-JS", file, line_of(text), name, source, self.removed.js(name))
        for rule in self.rules["manifest_data"]:
            for data in list(manifest.get("data") or []) + list(manifest.get("demo") or []):
                if re.search(rule["pattern"], data):
                    self.add(rule, file, line_of(data), data, source)

    def scan_csv(self, rel, text):
        model = os.path.basename(rel)[:-4].split("-")[0]
        if "." not in model:
            return
        source = text.splitlines()
        series = self.model_gone(model)
        if series and model not in ("ir.model.access", "ir.rule"):  # those two have their own rule
            self.add("GONE-MODEL", rel, 1, model, source, series)
        try:
            header = next(csv.reader(io.StringIO(text)), [])
        except csv.Error:
            return
        for column in header:
            name = re.split(r"[/:@.]", column)[0]
            series = self.field_gone(model, name)
            if series:
                self.add("GONE-FIELD", rel, 1, "%s.%s" % (model, name), source, series)

    # ---------------------------------------------------------------- JavaScript
    def scan_js(self, rel, text):
        if not rel.startswith("static/"):
            return
        code = blank_js_comments(text)
        source = text.splitlines()
        for match in JS_IMPORT_RE.finditer(code):
            series = self.removed.js(match.group(1))
            if series and not match.group(1).startswith("@%s/" % self.module):
                self.add("GONE-JS", rel, code.count("\n", 0, match.start(1)) + 1, match.group(1), source, series)
        for rule, regex in self.regexes:
            for match in regex.finditer(code):
                self.add(rule, rel, code.count("\n", 0, match.start()) + 1, match.group(1) if match.groups() else "", source)

    # ---------------------------------------------------------------- XML
    def scan_xml(self, rel, raw, text):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True, huge_tree=False)
        try:
            root = etree.fromstring(raw, parser)
        except (etree.XMLSyntaxError, ValueError) as err:
            self.unread.append((rel, str(err)[:150]))
            return
        static = rel.startswith("static/")
        source = text.splitlines()
        self.run_xpaths(root, rel, source, static)
        if static:
            for rule, regex in self.attr_regexes:
                node = next((n for n in root.iter(etree.Element) for a, v in n.attrib.items() if a.startswith("t-") and regex.search(v)), None)
                if node is not None:
                    self.add(rule, rel, node.sourceline, "", source)
            return
        for node in root.iter(etree.Element):
            self.check_xmlids(node, rel, source)
        for record in root.iter("record"):
            self.check_record(record, rel, source)

    def run_xpaths(self, root, rel, source, static=False):
        for rule, xpath in self.xpaths:
            if static != (rule["matcher"] == "xpath_static"):
                continue
            for hit in xpath(root):
                node = hit.getparent() if hasattr(hit, "getparent") and isinstance(hit, str) else hit
                if node is not None and hasattr(node, "sourceline"):
                    self.add(rule, rel, node.sourceline, "", source)

    def check_xmlids(self, node, rel, source):
        for attr in XMLID_ATTRS:
            value = node.get(attr)
            if not value or "." not in value:
                continue
            for match in XMLID_RE.finditer(value):
                series = self.xmlid_gone(match.group(0))
                if not series:
                    continue
                known = self.removed._xmlids.get(match.group(0))
                # A module name in front of a dot inside an expression may be a plain variable.
                if known or attr in ("ref", "parent", "action", "groups", "inherit_id", "t-call"):
                    self.add("GONE-XMLID", rel, node.sourceline, match.group(0), source, series)

    def check_record(self, record, rel, source):
        model = record.get("model") or ""
        series = self.model_gone(model)
        if series:
            if model not in ("ir.model.access", "ir.rule"):
                self.add("GONE-MODEL", rel, record.sourceline, model, source, series)
            return
        for field in record.findall("field"):
            series = self.field_gone(model, field.get("name") or "")
            if series:
                self.add("GONE-FIELD", rel, field.sourceline, "%s.%s" % (model, field.get("name")), source, series)
        if model != "ir.ui.view":
            for field in record.findall("field"):
                if field.get("name") in ("model", "res_model", "model_name") and (field.text or "").strip():
                    series = self.model_gone(field.text.strip())
                    if series:
                        self.add("GONE-MODEL", rel, field.sourceline, field.text.strip(), source, series)
            return
        target = next(((f.text or "").strip() for f in record.findall("field") if f.get("name") == "model"), "")
        arch = next((f for f in record.findall("field") if f.get("name") == "arch"), None)
        series = target and self.model_gone(target)
        if series:
            self.add("GONE-MODEL", rel, record.sourceline, target, source, series)
        elif target and arch is not None:
            self.check_arch(arch, target, rel, source)

    def check_arch(self, node, model, rel, source):
        """Fields of ``model`` named directly in a view; fields inside a sub-view belong to another model."""
        for child in node.iterchildren(etree.Element):
            expr = child.get("expr") if child.tag == "xpath" else None
            names = XPATH_FIELD_RE.findall(expr) if expr else [child.get("name")] if child.tag == "field" else []
            if names and names[0]:
                series = self.field_gone(model, names[0])
                if series:
                    self.add("GONE-FIELD", rel, child.sourceline, "%s.%s" % (model, names[0]), source, series)
            # An xpath through a field that is still followed by a sub-view leads to another model.
            nested = bool(expr and names and re.search(r"field\s*\[[^\]]*\]\s*/", expr))
            if child.tag != "field" and not nested:
                self.check_arch(child, model, rel, source)

    # ---------------------------------------------------------------- code kept in the database
    def scan_code(self, label, code, model=None):
        tree = self.parse_python(label, code)
        if tree is not None:
            visitor = PythonVisitor(self, label, code.splitlines())
            visitor.names["model"] = visitor.names["record"] = visitor.names["records"] = visitor.names["self"] = model
            visitor.visit(tree)

    def scan_arch(self, label, arch, model, inherits=None):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True)
        try:
            root = etree.fromstring(arch.encode(), parser)
        except (etree.XMLSyntaxError, ValueError) as err:
            self.unread.append((label, str(err)[:150]))
            return
        source = arch.splitlines()
        if inherits:
            series = self.removed.xmlid(inherits)
            if series:
                self.add("GONE-XMLID", label, 0, inherits, None, series)
        wrapper = etree.Element("field", name="arch")
        wrapper.append(root)
        self.run_xpaths(wrapper, label, source)
        if model and not self.model_gone(model):
            self.check_arch(wrapper, model, label, source)


def assigned_name(st):
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
        return st.targets[0].id
    if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
        return st.target.id
    return None


def class_models(cls):
    """(_name, [_inherit...]) of a model class, from literal values only."""
    name, inherit = None, []
    for st in cls.body:
        target = assigned_name(st)
        if target == "_name":
            name = (literal_strings(st.value) or [None])[0]
        elif target == "_inherit":
            inherit = literal_strings(st.value)
    return name, inherit


def blank_js_comments(text):
    """Replace comments with spaces so line numbers stay right. Strings are left alone."""
    pattern = r"""("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)|/\*.*?\*/|(?<![:\\])//[^\n]*"""
    return re.sub(pattern, lambda m: m.group(1) or re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)


class PythonVisitor(ast.NodeVisitor):
    def __init__(self, scanner, file, source):
        self.s, self.file, self.source = scanner, file, source
        self.aliases = {}  # local name -> dotted import path
        self.names = {}  # local name -> model, for server actions
        self.models, self.owner, self.function, self.optional = [], None, None, 0

    def add(self, rule, node, detail="", series=None):
        self.s.add(rule, self.file, getattr(node, "lineno", 0), detail, self.source, series)

    def rules(self, matcher, name):
        return self.s.python_rules[matcher].get(name, ())

    # imports --------------------------------------------------------------
    def visit_Try(self, node):
        # An import with an ``except ImportError`` fallback already copes with both series.
        caught = {n for h in node.handlers for t in ([h.type] if h.type is not None else [])
                  for n in [getattr(x, "id", getattr(x, "attr", "")) for x in ast.walk(t)]}
        guarded = bool(caught & {"ImportError", "ModuleNotFoundError", "Exception"})
        self.optional += guarded
        for st in node.body:
            self.visit(st)
        self.optional -= guarded
        for st in node.handlers + node.orelse + node.finalbody:
            self.optional += guarded and isinstance(st, ast.ExceptHandler)
            self.visit(st)
            self.optional -= guarded and isinstance(st, ast.ExceptHandler)

    def check_import(self, node, module, name=None, usage=False):
        """``usage``: a dotted name in the code, such as tools.ustr. Its import line was already looked at."""
        if self.optional:
            return
        full = "%s.%s" % (module, name) if name else module
        hit = False
        if usage and self.s.removed.python(module):
            return
        for candidate in (full,) if usage else (full, module):
            for rule in self.rules("py_import", candidate):
                self.add(rule, node, full)
                hit = True
        if not hit and module.split(".")[0] == "odoo":
            own = "odoo.addons.%s" % self.s.module
            series = None if module == own or module.startswith(own + ".") else self.s.removed.python(module, name)
            if series:
                self.add("GONE-PYTHON", node, full, series)

    def visit_Import(self, node):
        for alias in node.names:
            self.aliases[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
            self.check_import(node, alias.name)

    def visit_ImportFrom(self, node):
        if node.level or not node.module:
            return
        for alias in node.names:
            if alias.name != "*":
                self.aliases[alias.asname or alias.name] = "%s.%s" % (node.module, alias.name)
            self.check_import(node, node.module, None if alias.name == "*" else alias.name)

    def dotted(self, node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name) and node.id in self.aliases:
            return ".".join([self.aliases[node.id]] + parts[::-1])
        return ""

    # classes and methods ----------------------------------------------------
    def visit_ClassDef(self, node):
        saved = self.models, self.owner
        name, inherit = class_models(node)
        self.owner = name or (inherit[0] if inherit else None)
        # Fields and methods of the class come from every model it extends.
        self.models = [m for m in dict.fromkeys(inherit + ([name] if name in inherit else [])) if m]
        for st in node.body:
            target = assigned_name(st)
            if self.owner and target:
                for rule in self.rules("py_class_attr", target):
                    self.add(rule, st, target)
                if target in ("_name", "_inherit", "_inherits"):
                    values = [k for key in st.value.keys if key is not None for k in literal_strings(key)] \
                        if isinstance(st.value, ast.Dict) else literal_strings(st.value)
                    for model in values if target != "_name" else ():
                        self.check_model(st, model)
            elif self.models and isinstance(st, ast.FunctionDef):
                for rule in self.rules("py_def", st.name):
                    self.add(rule, st, st.name)
                series, model = self.method_gone(st.name)
                if series:
                    calls_super = any(isinstance(c, ast.Attribute) and c.attr == st.name and is_super(c.value) for c in ast.walk(st))
                    self.add("GONE-METHOD-SUPER" if calls_super else "GONE-METHOD-OVERRIDE", st,
                             "%s.%s" % (model, st.name), series)
        self.generic_visit(node)
        self.models, self.owner = saved

    def method_gone(self, name):
        """(series, model) of the first extended model that lost this method."""
        return next(((s, m) for m in self.models for s in [self.s.removed.method(m, name)] if s), (None, None))

    def visit_FunctionDef(self, node):
        saved, self.function = self.function, node.name
        if self.models:
            for deco in node.decorator_list:
                func = deco.func if isinstance(deco, ast.Call) else None
                if isinstance(func, ast.Attribute) and func.attr in ("depends", "onchange", "constrains"):
                    for path in [s for a in deco.args for s in literal_strings(a)]:
                        self.check_field(deco, path.split(".")[0])
        self.generic_visit(node)
        self.function = saved

    visit_AsyncFunctionDef = visit_FunctionDef

    def check_model(self, node, model):
        series = self.s.model_gone(model)
        if series:
            self.add("GONE-MODEL", node, model, series)

    def check_field(self, node, name, model=None):
        for candidate in [model] if model else self.models:
            if (self.owner, name) in self.s.own_fields and not model:
                return
            series = self.s.field_gone(candidate, name)
            if series:
                self.add("GONE-FIELD", node, "%s.%s" % (candidate, name), series)
                return

    # expressions --------------------------------------------------------------
    def model_of(self, node):
        """The model of ``env['x']``, through sudo(), with_context() and the like. ``None`` when unknown."""
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                "sudo", "with_context", "with_company", "with_user", "with_env", "browse", "search", "create", "exists"):
            node = node.func.value
        if isinstance(node, ast.Subscript) and isinstance(node.value, (ast.Attribute, ast.Name)) \
                and getattr(node.value, "attr", getattr(node.value, "id", "")) == "env":
            return (literal_strings(node.slice) or [None])[0]
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        return None

    def visit_Subscript(self, node):
        model = self.model_of(node)
        if model:
            self.check_model(node, model)
        self.generic_visit(node)

    def visit_Attribute(self, node):
        for rule in self.rules("py_attr", node.attr):
            self.add(rule, node, node.attr)
        path = self.dotted(node)
        if path and "." in path and path.startswith("odoo"):
            module, name = path.rsplit(".", 1)
            if not self.optional:
                self.check_import(node, module, name, usage=True)
        if isinstance(node.value, ast.Name) and node.value.id == "self" and self.models:
            self.check_field(node, node.attr)
        else:
            model = self.model_of(node.value)
            if model:
                self.check_field(node, node.attr, model)
        self.generic_visit(node)

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
            for rule in self.rules("py_call", name):
                self.add(rule, func if func.lineno else node, name)
            for keyword in node.keywords:
                if self.dotted(func).startswith("odoo.fields."):
                    for rule in self.rules("py_field_param", keyword.arg or ""):
                        self.add(rule, keyword.value, keyword.arg)
                for rule in self.s.rules["py_kwarg"]:
                    call, arg, value = rule["pattern"].split()
                    if name == call and keyword.arg == arg and literal_strings(keyword.value) == [value]:
                        self.add(rule, keyword.value, "%s='%s'" % (arg, value))
            if self.dotted(func).startswith("odoo.fields.") and name in ("Many2one", "One2many", "Many2many"):
                comodel = literal_strings(node.args[0]) if node.args else [
                    s for k in node.keywords if k.arg == "comodel_name" for s in literal_strings(k.value)]
                if comodel:
                    self.check_model(node, comodel[0])
            model = self.model_of(func.value)
            own = isinstance(func.value, ast.Name) and func.value.id == "self" and self.models
            if own and (self.owner, name) not in self.s.own_methods or model:
                series, owner = (self.s.removed.method(model, name), model) if model else self.method_gone(name)
                if series:
                    self.add("GONE-METHOD-CALL", node, "%s.%s" % (owner, name), series)
            if name in DOMAIN_METHODS and (model or own) and node.args:
                self.check_domain(node.args[0], model)
            if name in VALUE_METHODS and (model or own) and node.args:
                self.check_values(node.args[0], model)
        self.generic_visit(node)

    def check_domain(self, node, model):
        for leaf in ast.walk(node):
            if isinstance(leaf, (ast.Tuple, ast.List)) and len(leaf.elts) == 3 and literal_strings(leaf.elts[1]):
                for name in literal_strings(leaf.elts[0]):
                    self.check_field(leaf, name.split(".")[0], model)

    def check_values(self, node, model):
        for values in node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]:
            if isinstance(values, ast.Dict):
                for key in values.keys:
                    for name in literal_strings(key) if key is not None else ():
                        self.check_field(key, name, model)

    def visit_Constant(self, node):
        if isinstance(node.value, str) and 3 < len(node.value) < 200:
            for value in node.value.split(","):  # groups="a.b,c.d"
                value = value.strip().lstrip("!")
                if XMLID_RE.fullmatch(value) and value in self.s.removed._xmlids and value.split(".")[0] != self.s.module:
                    self.add("GONE-XMLID", node, value, self.s.removed._xmlids[value])


def is_super(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"
