# -*- coding: utf-8 -*-
"""The scan and its results.

A scan reads module files, the list of installed modules and the customisations kept in the database.
It writes only to the ``upgrade.check.*`` tables: its own report.
"""
import logging
import math
import os
import sys
import time
from collections import Counter, defaultdict

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.modules.module import get_module_path

from .compat import ODOO_MAJOR
from .scanner import ModuleScanner, Removed, load_catalogue, read_manifest

_logger = logging.getLogger(__name__)

OWN_MODULE = "scidecs_upgrade_check"
TIME_BUDGET = 30  # seconds per click: stays below Odoo's default limit for one request
MAX_ITEMS = 500  # rows kept per kind of customisation
LARGE_ROWS, LARGE_BYTES = 1000000, 1024 ** 3

SERIES = [("17", "Odoo 17"), ("18", "Odoo 18"), ("19", "Odoo 19"), ("20", "Odoo 20")]
SEVERITIES = [("breaks", "Must fix"), ("review", "To review")]
CATEGORIES = [
    ("standard", "Odoo standard"), ("oca", "OCA"), ("third", "Third-party"), ("custom", "Custom"),
    ("studio", "Studio or imported"),
]
KINDS = [
    ("model", "Custom model"), ("field", "Custom field"), ("action", "Server action with code"),
    ("automation", "Automation rule"), ("cron", "Scheduled action with code"), ("view_edited", "Edited view"),
    ("view_added", "Added view"), ("table", "Large table"),
]
#: Points per item. Shown to the user next to the result, and explained in the README.
POINTS = {"custom": 2, "vendor": 1, "missing": 5, "gone": 2, "model": 2, "fields": 0.1, "code": 1, "views": 0.2, "table": 2}
MAX_EXTRA_FILES = 10
BANDS = [("small", "Small", 20), ("medium", "Medium", 60), ("large", "Large", 150), ("xlarge", "Very large", None)]


class UpgradeCheckRule(models.Model):
    _name = "upgrade.check.rule"
    _description = "Upgrade check rule"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    code = fields.Char(required=True, index=True)
    name = fields.Char(required=True)
    active = fields.Boolean(default=True, help="Switch off to leave this check out of the next scans.")
    series = fields.Selection(SERIES, string="Changed In", help="Empty: names that differ per version, taken from the list of removed names.")
    severity = fields.Selection(SEVERITIES, required=True)
    weight = fields.Integer(string="Points", required=True, help="Effort points for the first file in a module. Each further file adds 1.")
    matcher = fields.Char(required=True)
    pattern = fields.Char(required=True)
    why = fields.Text(string="Why It Matters", required=True)
    fix = fields.Text(string="What to Do", required=True)
    evidence = fields.Char(help="Where this was checked in the Odoo source code.")


class UpgradeCheckScan(models.Model):
    _name = "upgrade.check.scan"
    _description = "Upgrade readiness scan"
    _order = "id desc"

    name = fields.Char(compute="_compute_name", store=True)
    date = fields.Datetime(string="Scanned On", readonly=True)
    user_id = fields.Many2one("res.users", string="Scanned By", readonly=True, default=lambda self: self.env.user)
    installed_series = fields.Char(string="This Database", readonly=True, default=lambda self: "Odoo %s" % ODOO_MAJOR)
    code_series = fields.Selection(
        [s for s in SERIES if s[0] != "20"], string="Code Written For", required=True,
        default=lambda self: str(min(ODOO_MAJOR, 19)),
        help="Changes made after this version are checked. Choose an older version if some custom modules were never updated.")
    target_series = fields.Selection(
        [s for s in SERIES if int(s[0]) >= max(ODOO_MAJOR, 18)], string="Upgrade To", required=True, default="20")
    include_uninstalled = fields.Boolean(
        string="Include Modules Not Installed",
        help="Also check custom and third-party modules that are on the server but not installed here.")
    state = fields.Selection([("draft", "New"), ("running", "In Progress"), ("done", "Done")], string="Status", default="draft", readonly=True)
    module_ids = fields.One2many("upgrade.check.module", "scan_id", string="Modules", readonly=False)
    finding_ids = fields.One2many("upgrade.check.finding", "scan_id", string="Findings", readonly=True)
    item_ids = fields.One2many("upgrade.check.item", "scan_id", string="Customisations", readonly=True,
                               domain=[("kind", "!=", "table")])
    table_ids = fields.One2many("upgrade.check.item", "scan_id", string="Largest Tables", readonly=True,
                                domain=[("kind", "=", "table")])
    breaks_count = fields.Integer(string="Must Fix", readonly=True)
    review_count = fields.Integer(string="To Review", readonly=True)
    custom_count = fields.Integer(string="Added Modules", readonly=True)
    missing_count = fields.Integer(string="Missing on Disk", readonly=True)
    pending_count = fields.Integer(compute="_compute_pending")
    points = fields.Integer(readonly=True)
    band = fields.Selection([(b[0], b[1]) for b in BANDS], string="Effort Band", readonly=True)
    effort = fields.Json(readonly=True)
    stats = fields.Json(readonly=True)
    summary_html = fields.Html(compute="_compute_summary", sanitize=False)
    effort_html = fields.Html(compute="_compute_summary", sanitize=False)
    about_html = fields.Html(compute="_compute_about", sanitize=False)

    @api.depends("target_series", "date")
    def _compute_name(self):
        for scan in self:
            day = fields.Date.to_string(fields.Datetime.context_timestamp(scan, scan.date).date()) if scan.date else self.env._("new")
            scan.name = self.env._("Upgrade to Odoo %(target)s, %(day)s", target=scan.target_series or "", day=day)

    @api.depends("module_ids.state")
    def _compute_pending(self):
        for scan in self:
            scan.pending_count = len(scan.module_ids.filtered(lambda m: m.state == "pending"))

    @api.constrains("code_series", "target_series")
    def _check_series(self):
        for scan in self:
            if int(scan.code_series) >= int(scan.target_series):
                raise UserError(self.env._("Choose a target version that is newer than the version the code was written for."))

    # ---------------------------------------------------------------- running
    def action_run(self):
        """Start the scan, or go on with the modules a long scan left for the next click."""
        self.ensure_one()
        if self.state == "draft":
            self._start()
        if self.state == "running":
            self._continue()
        return True

    def action_scan_again(self):
        self.ensure_one()
        scan = self.create({
            "code_series": self.code_series, "target_series": self.target_series, "include_uninstalled": self.include_uninstalled})
        scan.action_run()
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": scan.id, "view_mode": "form"}

    def _start(self):
        self.write({"date": fields.Datetime.now(), "user_id": self.env.uid, "state": "running",
                    "stats": {"files": 0, "lines": 0, "unread": []}})
        self._list_modules()
        self._scan_database()

    def _continue(self):
        deadline = time.monotonic() + TIME_BUDGET
        rules, removed = self._rules(), self._removed()
        stats = dict(self.stats or {})
        for module in self.module_ids.filtered(lambda m: m.state == "pending"):
            if time.monotonic() > deadline:
                break
            scanner = ModuleScanner(rules, removed)
            path = self._module_path(module.name)
            if not path:
                module.state = "missing"
                continue
            findings = scanner.scan_module(path, module.name)
            self._store(findings, module)
            module.write({"state": "scanned", "files": scanner.files, "lines": scanner.lines})
            stats["files"] = stats.get("files", 0) + scanner.files
            stats["lines"] = stats.get("lines", 0) + scanner.lines
            stats["unread"] = (stats.get("unread") or []) + [
                ["%s/%s" % (module.name, file), reason] for file, reason in scanner.unread]
        self.stats = stats
        self.invalidate_recordset(["pending_count"])
        if not self.pending_count:
            self.state = "done"
        self._recompute_result()

    def _rules(self):
        """Rules for changes after the code's version, up to the target."""
        names = ["code", "name", "series", "severity", "weight", "matcher", "pattern"]
        return [r for r in self.env["upgrade.check.rule"].search_read([], names)
                if not r["series"] or int(self.code_series) < int(r["series"]) <= int(self.target_series)]

    def _removed(self):
        """Names Odoo dropped, minus the ones a custom module defines itself in this database."""
        standard = set(load_catalogue()["standard_modules"]) | {
            m.name for m in self.module_ids if m.category == "standard"}
        custom_fields, custom_models = set(), set()
        for removed in load_catalogue()["removed"].values():
            for model, names in removed["fields"].items():
                if model in self.env:
                    for name in names:
                        field = self.env[model]._fields.get(name)
                        if field and set(getattr(field, "_modules", None) or ()) - standard:
                            custom_fields.add((model, name))
            for model in removed["models"]:
                if model in self.env and getattr(self.env[model], "_original_module", None) not in standard | {None}:
                    custom_models.add(model)
        return Removed(self.code_series, self.target_series, custom_fields, custom_models)

    def _store(self, findings, module=None):
        rules = {r.code: r.id for r in self.env["upgrade.check.rule"].with_context(active_test=False).search([])}
        self.env["upgrade.check.finding"].create([{
            "scan_id": self.id, "module_id": module.id if module else False,
            "module_name": module.name if module else self.env._("Database"),
            "rule_id": rules[f["rule"]], "severity": f["severity"], "series": f["series"] or False, "file": f["file"],
            "line": f["line"], "hint": f["hint"], "excerpt": f["excerpt"],
            "detail": f["excerpt"][:80] if f["detail"] == f["name"] and f["excerpt"] else f["detail"],
        } for f in findings])

    # ---------------------------------------------------------------- modules
    @api.model
    def _module_path(self, name):
        return get_module_path(name, display_warning=False) or None

    @api.model
    def _odoo_folders(self):
        return {os.path.realpath(os.path.dirname(p)) for p in map(self._module_path, ("base", "web")) if p}

    def _list_modules(self):
        """One line per module. Standard modules are listed, not scanned."""
        removed = Removed(self.code_series, self.target_series)
        odoo_folders = self._odoo_folders()
        manual = {}
        for line in self.env["upgrade.check.module"].search([("category_manual", "=", True)], order="id"):
            manual[line.name] = line.category
        Module = self.env["ir.module.module"]
        installed = Module.search([("state", "in", ("installed", "to upgrade", "to remove"))])
        others = Module.search([("id", "not in", installed.ids)]) if self.include_uninstalled else Module
        values = []
        for module in installed + others:
            path = self._module_path(module.name)
            if module in others and not path:
                continue
            category, note = self._classify(module, path, odoo_folders)
            if module in others and category == "standard":
                continue
            category = manual.get(module.name, category)
            if module.name == OWN_MODULE:
                state, note = "skipped", self.env._("This app. Install the version made for the target.")
            elif category in ("standard", "studio"):
                state = "skipped"
            else:
                state = "pending" if path else "missing"
            values.append({
                "scan_id": self.id, "name": module.name, "title": module.shortdesc or module.name, "author": module.author or "",
                "version": module.latest_version or module.installed_version or "", "installed": module in installed,
                "category": category, "category_manual": module.name in manual, "state": state, "note": note,
                "gone_in": removed.module(module.name) if category == "standard" else False,
            })
        self.env["upgrade.check.module"].create(values)

    @api.model
    def _classify(self, module, path, odoo_folders):
        """(category, note) from the folder and the manifest. The user can correct it on the module line."""
        author, licence = (module.author or "").lower(), module.license or ""
        if module.name == "studio_customization" or "imported" in module._fields and module.imported:
            return "studio", ""
        known = module.name in load_catalogue()["standard_modules"]
        if path and os.path.realpath(os.path.dirname(path)) in odoo_folders or known and not path:
            return "standard", ""
        if author.startswith("odoo s.a") and (licence == "OEEL-1" or module.name.startswith("theme_")):
            return "standard", ""
        note = self.env._("Has the same name as an Odoo module but is in another folder.") if known else ""
        manifest = read_manifest(path) or {} if path else {}
        website = str(manifest.get("website") or module.website or "").lower()
        if "odoo community association" in author or "github.com/oca" in website:
            return "oca", note
        if licence == "OPL-1" or manifest.get("price") or manifest.get("live_test_url") or module.name == OWN_MODULE:
            return "third", note
        return "custom", note

    # ---------------------------------------------------------------- database
    @api.model
    def _owners(self, model, ids):
        """{record id: module of its external ID}"""
        data = self.env["ir.model.data"].search_read([("model", "=", model), ("res_id", "in", ids)], ["res_id", "module", "name"])
        return {d["res_id"]: (d["module"], d["name"]) for d in data}

    def _scan_database(self):
        scanner = ModuleScanner(self._rules(), self._removed())
        category = {m.name: m.category for m in self.module_ids}
        items = defaultdict(list)
        totals = Counter()

        def add(kind, record, **values):
            totals[kind] += 1
            if len(items[kind]) < MAX_ITEMS:
                items[kind].append(dict(values, scan_id=self.id, kind=kind, res_model=record._name, res_id=record.id))

        for model in self.env["ir.model"].search([("state", "=", "manual")]):
            add("model", model, name=model.name, technical=model.model)
        for field in self.env["ir.model.fields"].search([("state", "=", "manual")], order="model, name"):
            code = self._code_lines(field.compute)
            if field.model.startswith("x_") and field.name in ("x_name",):
                continue
            add("field", field, name=field.field_description, technical="%s.%s" % (field.model, field.name), code_lines=code,
                note=field.ttype)
            label = self.env._("Custom field: %s", "%s.%s" % (field.model, field.name))
            if code:
                scanner.scan_code(label, field.compute, field.model)
            series = scanner.model_gone(field.model)
            if series:
                scanner.add("GONE-MODEL", label, 0, field.model, None, series)

        actions = self.env["ir.actions.server"].with_context(active_test=False).search([("state", "=", "code")])
        owners = self._owners("ir.actions.server", actions.ids)
        crons = self.env["ir.cron"].with_context(active_test=False).search([])
        cron_owners = self._owners("ir.cron", crons.ids)
        cron_of = {cron.ir_actions_server_id.id: cron.id for cron in crons}
        for action in actions:
            module = (cron_owners.get(cron_of[action.id]) if action.id in cron_of else owners.get(action.id) or (None,)) or (None,)
            lines = self._code_lines(action.code)
            if not lines or category.get(module[0]) == "standard" or module[0] == OWN_MODULE:
                continue
            if category.get(module[0]) not in ("custom", "third", "oca"):
                add("cron" if action.id in cron_of else "action", action, name=action.name,
                    technical=action.model_id.model or "", code_lines=lines)
            scanner.scan_code(self.env._("Server action: %s", action.name), action.code, action.model_id.model)

        if "base.automation" in self.env:
            rules = self.env["base.automation"].with_context(active_test=False).search([])
            owners = self._owners("base.automation", rules.ids)
            for rule in rules:
                if category.get((owners.get(rule.id) or (None,))[0]) not in ("standard", "custom", "third", "oca"):
                    code = sum(self._code_lines(a.code) for a in rule.action_server_ids if a.state == "code")
                    add("automation", rule, name=rule.name, technical=rule.model_id.model or "", code_lines=code)

        self._scan_views(scanner, category, add)
        self._scan_server(scanner)
        for table in self._tables():
            if table["large"]:
                totals["table"] += 1
            items["table"].append({"scan_id": self.id, "kind": "table", "name": table["label"], "technical": table["name"],
                                   "rows": table["rows"], "size_mb": table["mb"], "large": table["large"]})
        self.env["upgrade.check.item"].create([v for rows in items.values() for v in rows])
        self._store(scanner.result())
        self.stats = dict(self.stats or {}, items=dict(totals), database_mb=self._database_mb(),
                          unread=(self.stats or {}).get("unread", []) + [list(u) for u in scanner.unread])

    def _scan_views(self, scanner, category, add):
        View = self.env["ir.ui.view"].with_context(active_test=False, lang=None)
        edited = View.search([("arch_updated", "=", True)])
        with_id = self.env["ir.model.data"].search([("model", "=", "ir.ui.view")])
        studio = with_id.filtered(lambda d: category.get(d.module) == "studio" or d.module == "studio_customization")
        added = View.search([("id", "not in", with_id.mapped("res_id"))]) | View.browse(studio.mapped("res_id")).exists()
        ids = self._owners("ir.ui.view", (edited | added).ids)
        for view in edited | added:
            owner = category.get((ids.get(view.id) or (None,))[0])
            website = "website_id" in view._fields and view.website_id or view.type == "qweb" and view in added
            add("view_added" if view in added else "view_edited", view, name=view.name,
                technical=".".join(ids[view.id]) if view.id in ids else view.key or "",
                note=self.env._("Updating the module can undo this edit. Move it to a view of its own.") if view not in added
                else self.env._("Website page or printed document") if website else view.model or "")
            if owner in ("standard", "custom", "third", "oca"):
                continue  # the rest of this view is the module's own text, which comes with the module's new version
            label = self.env._("View: %s", ".".join(ids[view.id]) if view.id in ids else view.name)
            parent = view.inherit_id.xml_id if view.inherit_id else ""
            scanner.scan_arch(label, view.arch_db or "<t/>", view.model, parent)

    def _scan_server(self, scanner):
        python = sys.version_info[:2]
        self.env.cr.execute("SHOW server_version_num")
        postgres = int(self.env.cr.fetchone()[0]) // 10000
        label = self.env._("Server")
        for rule in scanner.rules["server_python"]:
            if python < tuple(int(n) for n in rule["pattern"].split(".")):
                scanner.add(rule, label, 0, self.env._("Python %(now)s, needs %(minimum)s", now="%d.%d" % python, minimum=rule["pattern"]))
        for rule in sorted(scanner.rules["server_postgres"], key=lambda r: -int(r["pattern"]))[:1]:
            if postgres < int(rule["pattern"]):
                scanner.add(rule, label, 0, self.env._(
                    "PostgreSQL %(now)s, minimum %(minimum)s", now=postgres, minimum=rule["pattern"]))

    @api.model
    def _code_lines(self, code):
        return len([l for l in (code or "").splitlines() if l.strip() and not l.strip().startswith("#")])

    @api.model
    def _database_mb(self):
        self.env.cr.execute("SELECT pg_database_size(current_database())")
        return round(self.env.cr.fetchone()[0] / 1024 ** 2)

    @api.model
    def _tables(self, limit=15):
        """The biggest tables. Row counts are PostgreSQL's own estimates, so big tables are not counted one by one."""
        self.env.cr.execute("""
            SELECT c.relname, c.reltuples::bigint, pg_total_relation_size(c.oid)
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p')
          ORDER BY pg_total_relation_size(c.oid) DESC, c.relname
             LIMIT %s""", [limit])
        labels = {model._table: model._description for model in self.env.values() if not model._abstract}
        return [{"name": name, "label": labels.get(name) or name, "rows": min(max(rows, 0), 2 ** 31 - 1), "mb": round(size / 1024 ** 2, 1),
                 "large": rows >= LARGE_ROWS or size >= LARGE_BYTES} for name, rows, size in self.env.cr.fetchall()]

    # ---------------------------------------------------------------- result
    def _recompute_result(self):
        """Counts and effort points, from the stored lines."""
        for scan in self:
            own = scan.module_ids.filtered(lambda m: m.category == "custom")
            vendor = scan.module_ids.filtered(lambda m: m.category in ("oca", "third") and m.name != OWN_MODULE)
            mine = scan.finding_ids.filtered(lambda f: not f.module_id or f.module_id.category == "custom")
            groups = defaultdict(set)
            for finding in mine:
                groups[finding.module_name, finding.rule_id].add(finding.file)
            work = Counter()
            for (_module, rule), files in groups.items():
                work[rule.severity] += rule.weight + min(len(files) - 1, MAX_EXTRA_FILES)
            missing = (own | vendor).filtered(lambda m: m.state == "missing")
            gone = scan.module_ids.filtered("gone_in")
            items = Counter((scan.stats or {}).get("items") or {})
            code = items["action"] + items["automation"] + items["cron"]
            views = items["view_edited"] + items["view_added"]
            rows = [
                ("breaks", len(mine.filtered(lambda f: f.severity == "breaks")), work["breaks"]),
                ("review", len(mine.filtered(lambda f: f.severity == "review")), work["review"]),
                ("custom", len(own - missing), POINTS["custom"] * len(own - missing)),
                ("vendor", len(vendor - missing), POINTS["vendor"] * len(vendor - missing)),
                ("missing", len(missing), POINTS["missing"] * len(missing)),
                ("gone", len(gone), POINTS["gone"] * len(gone)),
                ("model", items["model"], POINTS["model"] * items["model"]),
                ("fields", items["field"], math.ceil(round(POINTS["fields"] * items["field"], 4))),
                ("code", code, POINTS["code"] * code),
                ("views", views, math.ceil(round(POINTS["views"] * views, 4))),
                ("table", items["table"], POINTS["table"] * items["table"]),
            ]
            points = sum(row[2] for row in rows)
            scan.write({
                "effort": [list(row) for row in rows], "points": points,
                "band": next(b[0] for b in BANDS if b[2] is None or points <= b[2]) if scan.state == "done" else False,
                "breaks_count": len(scan.finding_ids.filtered(lambda f: f.severity == "breaks")),
                "review_count": len(scan.finding_ids.filtered(lambda f: f.severity == "review")),
                "custom_count": len(own | vendor), "missing_count": len(missing),
            })

    def _effort_labels(self):
        return {
            "breaks": self.env._("Must-fix findings in your own code"), "review": self.env._("Findings to review in your own code"),
            "custom": self.env._("Custom modules to test"), "vendor": self.env._("OCA and third-party modules to replace with a new version"),
            "missing": self.env._("Installed modules whose code is not on this server"),
            "gone": self.env._("Odoo modules that are not in the target Community version"), "model": self.env._("Custom models"),
            "fields": self.env._("Custom fields"), "code": self.env._("Server actions, scheduled actions and automation rules"),
            "views": self.env._("Edited or added views"), "table": self.env._("Large tables"),
        }

    def _effort_rows(self):
        labels = self._effort_labels()
        return [(labels[key], count, points) for key, count, points in self.effort or []]

    def _next_steps(self):
        """Plain sentences about this scan, most important first."""
        self.ensure_one()
        effort = {row[0]: row[1] for row in self.effort or []}
        steps = []
        if self.pending_count:
            steps.append(self.env._("Click Continue Scan to finish. Modules still waiting: %s.", self.pending_count))
        if effort.get("breaks"):
            steps.append(self.env._("Fix the must-fix findings in your own code (%s) before a test upgrade. Until then the module does not load, or something in it stops working.", effort["breaks"]))
        vendor = self.finding_ids.filtered(lambda f: f.module_id.category in ("oca", "third"))
        if effort.get("vendor"):
            steps.append(self.env._("Ask the publishers of your OCA and third-party modules (%(modules)s) for an Odoo %(target)s version.",
                           modules=effort["vendor"], target=self.target_series)
                         + (" " + self.env._("Findings in those modules (%s) are normally theirs to fix.", len(vendor)) if vendor else ""))
        if effort.get("missing"):
            steps.append(self.env._("Find the code of installed modules that are not on this server (%s). It was not checked.", effort["missing"]))
        if effort.get("gone"):
            steps.append(self.env._("Some Odoo modules you use are not in the target Community version (%s). Check where each feature went: merged, moved to Enterprise or dropped.", effort["gone"]))
        if effort.get("code") or effort.get("views") or effort.get("fields") or effort.get("model"):
            steps.append(self.env._("Go through the Customisations tab with the people who use them. What nobody needs does not have to be upgraded."))
        if effort.get("table"):
            steps.append(self.env._("Large tables make the upgrade itself take longer. Time it on a copy, and archive what you can."))
        if not steps:
            steps.append(self.env._("Nothing was found that is known to break. Run a test upgrade on a copy to be sure."))
        unread = (self.stats or {}).get("unread")
        if unread:
            steps.append(self.env._("Some files could not be read, so they were not checked (%s). They are listed under About This Scan.", len(unread)))
        return steps

    @api.depends("effort", "stats", "state", "points", "band", "module_ids.state")
    def _compute_summary(self):
        for scan in self:
            if scan.state == "draft":
                scan.summary_html = scan.effort_html = False
                continue
            scan.summary_html = Markup("<ol class='mb-0'>%s</ol>") % Markup("").join(
                Markup("<li class='mb-1'>%s</li>") % step for step in scan._next_steps())
            body = Markup("").join(
                Markup("<tr%s><td>%s</td><td class='text-end'>%s</td><td class='text-end'>%s</td></tr>") % (
                    Markup(" class='text-muted'") if not count else "", label, count, points)
                for label, count, points in scan._effort_rows())
            scan.effort_html = Markup(
                "<table class='table table-sm mb-2'><thead><tr><th>%s</th><th class='text-end'>%s</th><th class='text-end'>%s</th></tr>"
                "</thead><tbody>%s</tbody><tfoot><tr><th>%s</th><th></th><th class='text-end'>%s</th></tr></tfoot></table>") % (
                self.env._("What was found"), self.env._("Count"), self.env._("Points"), body, self.env._("Total"), scan.points)

    @api.depends("stats", "code_series", "target_series", "item_ids")
    def _compute_about(self):
        for scan in self:
            stats = scan.stats or {}
            lines = [
                self.env._("Checked: changes after Odoo %(code)s, up to Odoo %(target)s. %(files)s files with %(lines)s lines were read.",
                  code=scan.code_series, target=scan.target_series, files=stats.get("files", 0), lines=stats.get("lines", 0)),
                self.env._("Database size: %s MB.", stats.get("database_mb", 0)),
                self.env._("The list of removed names comes from Odoo Community. For Enterprise modules, removed names are not known. "
                  "Something that left Community may live on in Enterprise."),
                self.env._("This is a check of the text of the code. It finds known changes, not every possible problem, and it can list "
                  "code that already copes with both versions. Only a test upgrade on a copy shows whether everything works."),
                self.env._("Screens and styles (SCSS), data inside records, and the behaviour of standard Odoo features are not checked."),
            ]
            if scan.code_series == "17":
                lines.append(self.env._(
                    "From Odoo 17 to 18 only the written rules are checked. There is no list of names removed in Odoo 18."))
            items = stats.get("items") or {}
            cut = [kind for kind, total in items.items() if kind != "table" and total > MAX_ITEMS]
            if cut:
                labels = dict(KINDS)
                lines.append(self.env._("Only the first %(limit)s are listed of: %(kinds)s. All of them are counted.",
                               limit=MAX_ITEMS, kinds=", ".join(labels[k] for k in cut)))
            html = Markup("<ul>%s</ul>") % Markup("").join(Markup("<li>%s</li>") % line for line in lines)
            unread = stats.get("unread") or []
            if unread:
                html += Markup("<p><b>%s</b></p><ul>%s</ul>") % (
                    self.env._("Files that could not be read, and were not checked"),
                    Markup("").join(Markup("<li>%s: %s</li>") % (file, reason) for file, reason in unread[:100]))
            scan.about_html = html

    def _band_help(self):
        return self.env._(
            "Small: up to 20 points. Medium: up to 60. Large: up to 150. Very large: more than 150. "
            "Points compare the size of the work. They are not hours, a price or a promise.")

    def _report_findings(self, limit=400):
        """[(module line or False, name, [findings])] for the printed report, plus how many were left out."""
        order = {"custom": 1, "oca": 2, "third": 2}
        findings = self.finding_ids.sorted(lambda f: (
            order.get(f.module_id.category, 0), f.module_name, 0 if f.severity == "breaks" else 1, f.rule_id.sequence, f.file, f.line))
        groups = []
        for finding in findings[:limit]:
            if not groups or groups[-1][0] != finding.module_name:
                groups.append((finding.module_name, self.env["upgrade.check.finding"].browse()))
            groups[-1] = (groups[-1][0], groups[-1][1] | finding)
        return {"groups": groups, "hidden": max(len(findings) - limit, 0)}

    def action_open_findings(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("scidecs_upgrade_check.action_upgrade_check_finding")
        action["domain"] = [("scan_id", "=", self.id)]
        severity = self.env.context.get("severity")
        action["context"] = {"search_default_%s" % severity: 1} if severity in ("breaks", "review") else {}
        return action

    def action_print(self):
        self.ensure_one()
        return self.env.ref("scidecs_upgrade_check.action_report_upgrade_check").report_action(self, config=False)


class UpgradeCheckModule(models.Model):
    _name = "upgrade.check.module"
    _description = "Module in an upgrade scan"
    _order = "scan_id desc, category_order, name"

    scan_id = fields.Many2one("upgrade.check.scan", required=True, ondelete="cascade", index=True)
    name = fields.Char(string="Technical Name", readonly=True)
    title = fields.Char(string="Module", readonly=True)
    author = fields.Char(readonly=True)
    version = fields.Char(readonly=True)
    installed = fields.Boolean(readonly=True)
    category = fields.Selection(CATEGORIES, string="Type", required=True, help="Change it if the app guessed wrong. The next scans remember it.")
    category_order = fields.Integer(compute="_compute_category_order", store=True)
    category_manual = fields.Boolean(readonly=True)
    state = fields.Selection([
        ("pending", "Waiting"), ("scanned", "Checked"), ("missing", "Code not on server"), ("skipped", "Listed only")], string="Status", readonly=True)
    gone_in = fields.Selection(SERIES, string="Not in Community From", readonly=True,
                               help="The module is not in Odoo Community from this version. It may have been merged, moved to Enterprise or dropped.")
    note = fields.Char(readonly=True)
    files = fields.Integer(readonly=True)
    lines = fields.Integer(string="Lines of Code", readonly=True)
    finding_ids = fields.One2many("upgrade.check.finding", "module_id", readonly=True)
    breaks_count = fields.Integer(string="Must Fix", compute="_compute_counts")
    review_count = fields.Integer(string="To Review", compute="_compute_counts")

    @api.depends("category")
    def _compute_category_order(self):
        order = {"custom": 1, "third": 2, "oca": 3, "studio": 4, "standard": 5}
        for module in self:
            module.category_order = order.get(module.category, 9)

    @api.depends("finding_ids.severity")
    def _compute_counts(self):
        for module in self:
            module.breaks_count = len(module.finding_ids.filtered(lambda f: f.severity == "breaks"))
            module.review_count = len(module.finding_ids) - module.breaks_count

    def write(self, vals):
        if "category" in vals and "category_manual" not in vals:
            vals = dict(vals, category_manual=True)
            result = super().write(vals)
            for module in self:
                # A module that was only listed gets its turn once it is known to be custom or third-party.
                if module.category in ("custom", "third", "oca") and module.state == "skipped" and module.name != OWN_MODULE:
                    module.state = "pending" if self.env["upgrade.check.scan"]._module_path(module.name) else "missing"
                    if module.state == "pending":
                        module.scan_id.state = "running"
            self.scan_id._recompute_result()
            return result
        return super().write(vals)


class UpgradeCheckFinding(models.Model):
    _name = "upgrade.check.finding"
    _description = "Upgrade finding"
    _order = "scan_id desc, severity, module_name, file, line, id"

    scan_id = fields.Many2one("upgrade.check.scan", required=True, ondelete="cascade", index=True)
    module_id = fields.Many2one("upgrade.check.module", string="Module Line", ondelete="cascade", index=True)
    module_name = fields.Char(string="Module", readonly=True)
    category = fields.Selection(related="module_id.category", store=True, string="Module Type")
    rule_id = fields.Many2one("upgrade.check.rule", string="Problem", required=True, ondelete="cascade")
    severity = fields.Selection(SEVERITIES, required=True, readonly=True)
    series = fields.Selection(SERIES, string="Changed In", readonly=True)
    file = fields.Char(readonly=True)
    line = fields.Integer(readonly=True)
    location = fields.Char(string="Where", compute="_compute_location")
    detail = fields.Char(string="Found", readonly=True)
    hint = fields.Char(string="Use Instead", readonly=True)
    excerpt = fields.Char(string="Code", readonly=True)
    why = fields.Text(related="rule_id.why")
    fix = fields.Text(related="rule_id.fix")

    @api.depends("file", "line")
    def _compute_location(self):
        for finding in self:
            finding.location = "%s:%s" % (finding.file, finding.line) if finding.line else finding.file

    @api.depends("detail", "rule_id")
    def _compute_display_name(self):
        for finding in self:
            finding.display_name = finding.rule_id.name


class UpgradeCheckItem(models.Model):
    _name = "upgrade.check.item"
    _description = "Customisation kept in the database"
    _order = "scan_id desc, kind, size_mb desc, name, id"

    scan_id = fields.Many2one("upgrade.check.scan", required=True, ondelete="cascade", index=True)
    kind = fields.Selection(KINDS, required=True, readonly=True)
    name = fields.Char(readonly=True)
    technical = fields.Char(string="Technical Name", readonly=True)
    note = fields.Char(readonly=True)
    code_lines = fields.Integer(string="Lines of Code", readonly=True)
    rows = fields.Integer(string="Rows (Estimate)", readonly=True)
    size_mb = fields.Float(string="Size (MB)", digits=(16, 1), readonly=True)
    large = fields.Boolean(readonly=True)
    res_model = fields.Char(readonly=True)
    res_id = fields.Integer(readonly=True)

    def action_open(self):
        """Open the customisation itself, if it still exists."""
        self.ensure_one()
        if not self.res_model or self.res_model not in self.env or not self.env[self.res_model].browse(self.res_id).exists():
            raise UserError(self.env._("This record no longer exists. Run the scan again."))
        return {"type": "ir.actions.act_window", "res_model": self.res_model, "res_id": self.res_id, "view_mode": "form"}
