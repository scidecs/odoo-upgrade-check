# -*- coding: utf-8 -*-
import json
import shutil
import tempfile
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from ..models import upgrade_check
from ..models.compat import ODOO_MAJOR
from .common import NEW_MODULE, OLD_MODULE, write_module

GROUPS = "groups_id" if ODOO_MAJOR < 19 else "group_ids"


@tagged("post_install", "-at_install")
class TestScan(TransactionCase):

    def setUp(self):
        super().setUp()
        self.Scan = self.env["upgrade.check.scan"]
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.paths = {}
        original = type(self.Scan)._module_path
        paths = self.paths

        def module_path(model, name):
            return paths[name] if name in paths else original(model, name)
        patcher = patch.object(type(self.Scan), "_module_path", module_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_module(self, name, files=None, **values):
        self.paths[name] = write_module(self.folder, name, files) if files else None
        return self.env["ir.module.module"].create(dict(
            {"name": name, "shortdesc": name, "state": "installed", "author": "Our IT", "license": "LGPL-3"}, **values))

    def new_scan(self, **values):
        scan = self.Scan.create(dict({"code_series": "17"}, **values))
        scan.action_run()
        return scan

    def line(self, scan, name):
        return scan.module_ids.filtered(lambda m: m.name == name)

    # ------------------------------------------------------------------ main flow
    def test_database_without_custom_code(self):
        scan = self.Scan.create({})
        self.assertEqual((scan.state, scan.target_series), ("draft", "20"))
        self.assertFalse(scan.summary_html)
        scan.action_run()
        self.assertEqual(scan.state, "done")
        base = self.line(scan, "base")
        self.assertEqual((base.category, base.state), ("standard", "skipped"))
        self.assertFalse(scan.module_ids.filtered(lambda m: m.category == "custom"))
        self.assertEqual(self.line(scan, "scidecs_upgrade_check").state, "skipped")
        self.assertFalse(scan.finding_ids.filtered("module_id"))
        self.assertTrue(scan.table_ids)
        self.assertFalse(scan.item_ids.filtered(lambda i: i.kind == "table"))
        self.assertIn(scan.band, ("small", "medium"))
        self.assertIn("<li", scan.summary_html)
        self.assertIn("Enterprise", scan.about_html)

    def test_custom_modules(self):
        self.add_module("old_module", OLD_MODULE)
        self.add_module("new_module", NEW_MODULE)
        self.add_module("lost_module")
        self.add_module("oca_module", {"__manifest__.py": '{"name": "O", "website": "https://github.com/OCA/web"}'},
                        author="Someone, Odoo Community Association (OCA)")
        self.add_module("shop_module", OLD_MODULE, license="OPL-1", author="Vendor")
        scan = self.new_scan()
        self.assertEqual(scan.state, "done")
        self.assertEqual({n: (self.line(scan, n).category, self.line(scan, n).state) for n in (
            "old_module", "new_module", "lost_module", "oca_module", "shop_module")}, {
            "old_module": ("custom", "scanned"), "new_module": ("custom", "scanned"), "lost_module": ("custom", "missing"),
            "oca_module": ("oca", "scanned"), "shop_module": ("third", "scanned")})
        old = self.line(scan, "old_module")
        self.assertGreater(old.breaks_count, 10)
        self.assertFalse(self.line(scan, "new_module").finding_ids)
        self.assertEqual(scan.missing_count, 1)
        self.assertEqual(scan.custom_count, 5)
        finding = old.finding_ids.filtered(lambda f: f.rule_id.code == "PY-SQL-CONSTRAINTS")
        self.assertTrue(finding.location.startswith("models.py:"))
        self.assertTrue(finding.why and finding.fix)
        # The vendor's findings are listed, but not counted as own work.
        rows = {row[0]: row for row in scan.effort}
        own = scan.finding_ids.filtered(lambda f: f.severity == "breaks" and f.module_name != "shop_module")
        self.assertEqual(rows["breaks"][1], len(own))
        self.assertEqual(rows["missing"][1:], [1, 5])
        self.assertEqual(scan.points, sum(row[2] for row in scan.effort))
        action = scan.with_context(severity="breaks").action_open_findings()
        self.assertEqual(self.env["upgrade.check.finding"].search_count(action["domain"]), len(scan.finding_ids))
        # Scan Again leaves the first report as it was.
        count = len(scan.finding_ids)
        again = self.Scan.browse(scan.action_scan_again()["res_id"])
        self.assertNotEqual(again, scan)
        self.assertEqual((len(again.finding_ids), len(scan.finding_ids)), (count, count))

    def test_report(self):
        self.add_module("old_module", OLD_MODULE)
        self.add_module("evil_module", NEW_MODULE, shortdesc="<script>alert(1)</script>")
        scan = self.new_scan()
        html = self.env["ir.actions.report"]._render_qweb_html("scidecs_upgrade_check.report_upgrade_check", scan.ids)[0].decode()
        self.assertIn("models.py:", html)
        self.assertIn("How the effort band was worked out", html)
        self.assertNotIn("<script>alert(1)", html)
        self.assertEqual(scan.action_print()["type"], "ir.actions.report")
        self.assertGreater(scan._report_findings(limit=3)["hidden"], 0)

    def test_nothing_else_changes(self):
        """The scan writes to its own tables only."""
        self.add_module("old_module", OLD_MODULE)
        self.env.flush_all()
        self.env.cr.execute("SELECT relname, n_tup_ins + n_tup_upd + n_tup_del FROM pg_stat_xact_user_tables")
        before = dict(self.env.cr.fetchall())
        self.new_scan()
        self.env.flush_all()
        self.env.cr.execute("SELECT relname, n_tup_ins + n_tup_upd + n_tup_del FROM pg_stat_xact_user_tables")
        changed = {table for table, writes in self.env.cr.fetchall() if writes != before.get(table, 0)}
        self.assertTrue(changed)
        self.assertFalse({table for table in changed if not table.startswith("upgrade_check_")})

    def test_long_scan_goes_on_with_the_next_click(self):
        self.add_module("m1", OLD_MODULE)
        self.add_module("m2", OLD_MODULE)
        scan = self.Scan.create({"code_series": "17"})
        with patch.object(upgrade_check, "TIME_BUDGET", -1):
            scan.action_run()
        self.assertEqual((scan.state, scan.pending_count, scan.band), ("running", 2, False))
        self.assertIn("Modules still waiting: 2", scan.summary_html)
        scan.action_run()
        self.assertEqual((scan.state, scan.pending_count), ("done", 0))
        self.assertTrue(scan.band)
        self.assertEqual(len(self.line(scan, "m1").finding_ids), len(self.line(scan, "m2").finding_ids))
        findings = len(scan.finding_ids)
        scan.action_run()
        self.assertEqual(len(scan.finding_ids), findings, "A finished scan is not run twice")

    def test_type_can_be_corrected_and_is_remembered(self):
        self.add_module("shop_module", OLD_MODULE)
        scan = self.new_scan()
        points = scan.points
        self.line(scan, "shop_module").category = "third"
        self.assertLess(scan.points, points)
        self.assertEqual(self.line(self.new_scan(), "shop_module").category, "third")

    def test_modules_that_are_not_installed(self):
        self.add_module("spare_module", OLD_MODULE, state="uninstalled")
        self.assertFalse(self.line(self.new_scan(), "spare_module"))
        line = self.line(self.new_scan(include_uninstalled=True), "spare_module")
        self.assertTrue(line.breaks_count)
        self.assertFalse(line.installed)

    def test_rule_can_be_switched_off(self):
        self.add_module("old_module", OLD_MODULE)
        self.env["upgrade.check.rule"].search([("code", "in", ("PY-SQL-CONSTRAINTS", "GONE-FIELD"))]).active = False
        codes = self.new_scan().finding_ids.rule_id.mapped("code")
        self.assertNotIn("PY-SQL-CONSTRAINTS", codes)
        self.assertNotIn("GONE-FIELD", codes)

    def test_bad_input(self):
        if ODOO_MAJOR < 20:  # on Odoo 20 every choice on the screen is valid
            with self.assertRaises(UserError):
                self.Scan.create({"code_series": "19", "target_series": "19"})
        self.add_module("broken_module", {"__manifest__.py": "{'name': ", "x.py": "def (:\n", "<b>.xml": "<odoo>"})
        scan = self.new_scan()
        self.assertEqual(scan.state, "done")
        self.assertEqual(len(scan.stats["unread"]), 3)
        self.assertIn("broken_module/x.py", scan.about_html)
        self.assertNotIn("<b>.xml", scan.about_html)
        self.assertIn("not checked (3)", scan.summary_html)

    # ------------------------------------------------------------------ database
    def test_customisations(self):
        partner = self.env["ir.model"]._get("res.partner")
        self.env["ir.model"].create({"name": "Shelf", "model": "x_shelf"})
        self.env["ir.model.fields"].create({
            "name": "x_code", "model_id": partner.id, "ttype": "char", "field_description": "Shelf Code", "store": False,
            "depends": "name", "compute": "for r in self:\n    r['x_code'] = self.env['ir.config_parameter'].get_param('a')"})
        action = self.env["ir.actions.server"].create({
            "name": "Old action", "model_id": partner.id, "state": "code",
            "code": "# note\nrecord.toggle_active()"})
        self.env["ir.actions.server"].create({"name": "Only a comment", "model_id": partner.id, "state": "code", "code": "# nothing"})
        view = self.env["ir.ui.view"].create({
            "name": "partner.added", "model": "res.partner", "type": "form", "arch": "<form><field name='name'/></form>"})
        edited = self.env.ref("base.view_partner_form")
        edited.arch = edited.arch
        edited.arch_updated = True
        scan = self.new_scan(code_series="19") if ODOO_MAJOR == 20 else self.new_scan(code_series=str(ODOO_MAJOR))
        items = {(i.kind, i.name) for i in scan.item_ids}
        for expected in (("model", "Shelf"), ("field", "Shelf Code"), ("action", "Old action"), ("view_added", "partner.added"),
                         ("view_edited", edited.name)):
            self.assertIn(expected, items)
        self.assertNotIn(("action", "Only a comment"), items)
        item = scan.item_ids.filtered(lambda i: i.name == "Old action")
        self.assertEqual((item.code_lines, item.technical), (1, "res.partner"))
        self.assertEqual(item.action_open()["res_id"], action.id)
        found = {(f.file, f.rule_id.code) for f in scan.finding_ids if not f.module_id}
        self.assertIn(("Server action: Old action", "PY-TOGGLE-ACTIVE"), found)
        self.assertIn(("Custom field: res.partner.x_code", "PY-CONFIG-PARAM"), found)
        self.assertFalse(scan.finding_ids.filtered(lambda f: f.file.startswith("View:")), "Odoo's own text in an edited view")
        action.unlink()
        with self.assertRaises(UserError):
            item.action_open()
        self.assertTrue(view.exists())

    def test_server_versions(self):
        with patch.object(upgrade_check.sys, "version_info", (3, 10, 1)):
            scan = self.new_scan()
        self.assertIn("Python 3.10, needs 3.12", scan.finding_ids.mapped("detail"))

    # ------------------------------------------------------------------ access
    def _user(self, login, group, companies=None):
        companies = companies or self.env.company
        return self.env["res.users"].create({
            "name": login, "login": login, GROUPS: [fields.Command.set([self.env.ref(group).id])],
            "company_id": companies[0].id, "company_ids": [fields.Command.set(companies.ids)]})

    def test_only_administrators(self):
        scan = self.new_scan()
        user = self._user("upg_user", "base.group_user")
        for record in (scan, scan.module_ids[:1], scan.table_ids[:1], self.env["upgrade.check.rule"].search([], limit=1)):
            with self.assertRaises(AccessError):
                record.with_user(user).read(["display_name"])
        with self.assertRaises(AccessError):
            self.Scan.with_user(user).create({})
        with self.assertRaises(AccessError):
            scan.with_user(user).action_scan_again()

    def test_second_company_administrator(self):
        """Modules and customisations belong to the whole database, so every administrator sees the same scan."""
        company = self.env["res.company"].create({"name": "Second"})
        admin = self._user("upg_admin", "base.group_system", company)
        mine = self.Scan.with_user(admin).with_company(company).create({})
        mine.action_run()
        self.assertEqual(mine.state, "done")
        self.assertEqual(len(mine.module_ids), len(self.new_scan().module_ids))
        self.assertEqual(self.Scan.search([("id", "=", mine.id)]).user_id, admin)

    def test_usage_report_has_counts_only(self):
        self.add_module("old_module", OLD_MODULE)
        self.new_scan()
        usage = self.env["upgrade.check.usage"]
        stats = usage._stats()
        self.assertTrue(stats["findings"]["breaks"])
        text = json.dumps(usage._payload("heartbeat"))
        for private in ("old_module", "models.py", "groups_id", "sale.order"):
            self.assertNotIn(private, text)
