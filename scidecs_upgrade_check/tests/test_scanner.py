# -*- coding: utf-8 -*-
import os
import shutil
import tempfile

from odoo.tests import TransactionCase, tagged

from ..models.scanner import ModuleScanner, Removed, read_manifest
from .common import NEW_MODULE, OLD_MODULE, write_module


@tagged("post_install", "-at_install")
class TestScanner(TransactionCase):

    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.rules = self.env["upgrade.check.rule"].search_read([])

    def scan(self, name, files, source="17", target="20", **kwargs):
        rules = [r for r in self.rules if not r["series"] or int(source) < int(r["series"]) <= int(target)]
        scanner = ModuleScanner(rules, Removed(source, target, **kwargs))
        return scanner, scanner.scan_module(write_module(self.folder, name, files), name)

    def test_every_rule_finds_its_example(self):
        """Each rule has an example in the old module, for the upgrade step in which it matters."""
        found = set()
        for source, target in (("17", "18"), ("18", "19"), ("19", "20")):
            found |= {f["rule"] for f in self.scan("old_module", OLD_MODULE, source, target)[1]}
        expected = {r["code"] for r in self.rules if not r["matcher"].startswith("server_")}
        self.assertFalse(expected - found, "Rules without a hit")

    def test_place_and_replacement(self):
        findings = self.scan("old_module", OLD_MODULE)[1]
        by_detail = {f["detail"]: f for f in findings}
        groups = by_detail["res.users.groups_id"]
        self.assertEqual((groups["hint"], groups["series"], groups["severity"]), ("group_ids", "19", "breaks"))
        self.assertEqual(by_detail["sale.order.line.tax_id"]["hint"], "tax_ids")
        self.assertEqual(by_detail["stock.quant.package"]["hint"], "stock.package")
        source = OLD_MODULE["models.py"].splitlines()
        for finding in findings:
            if finding["file"] == "models.py":
                self.assertEqual(finding["excerpt"], source[finding["line"] - 1].strip()[:200])
        self.assertIn("_sql_constraints", by_detail["_sql_constraints"]["excerpt"])

    def test_one_problem_is_reported_once(self):
        findings = self.scan("old_module", OLD_MODULE)[1]
        places = [(f["file"], f["line"], f["detail"]) for f in findings]
        self.assertEqual(len(places), len(set(places)))
        rights = [f for f in findings if f["detail"] == "check_access_rights"]
        self.assertEqual([f["severity"] for f in rights], ["breaks"], "The more serious rule wins")

    def test_only_changes_on_the_way(self):
        details = {f["rule"] for f in self.scan("old_module", OLD_MODULE, "18", "19")[1]}
        self.assertIn("PY-SQL-CONSTRAINTS", details)
        self.assertNotIn("XML-TREE", details)
        self.assertNotIn("SEC-ACCESS-CSV", details)

    def test_modern_module_is_clean(self):
        """Own fields, guarded imports and fields of a sub-view are not mistaken for removed ones."""
        scanner, findings = self.scan("new_module", NEW_MODULE)
        self.assertFalse(findings)
        self.assertFalse(scanner.unread)

    def test_names_defined_by_other_custom_modules(self):
        files = {"__manifest__.py": '{"name": "X"}', "m.py": (
            "from odoo import models\nclass P(models.Model):\n    _inherit = 'res.partner'\n"
            "    def x(self):\n        return self.mobile, self.env['uom.category']\n")}
        self.assertEqual({f["detail"] for f in self.scan("m1", files)[1]}, {"res.partner.mobile", "uom.category"})
        self.assertFalse(self.scan("m2", files, custom_fields={("res.partner", "mobile")}, custom_models={"uom.category"})[1])

    def test_code_is_never_run(self):
        marker = os.path.join(self.folder, "ran")
        bomb = "open(%r, 'w').write('x')\nraise SystemExit\n" % marker
        scanner, findings = self.scan("bomb", {
            "__manifest__.py": bomb, "__init__.py": bomb, "models.py": bomb,
            "x.xml": '<!DOCTYPE a [<!ENTITY e SYSTEM "file://%s/secret">]><odoo><field name="a">&e;</field></odoo>' % self.folder})
        self.assertFalse(os.path.exists(marker))
        self.assertFalse(findings)
        self.assertIn(("__manifest__.py", "not a readable manifest"), scanner.unread)

    def test_bad_files_are_named(self):
        scanner, _findings = self.scan("bad", {
            "__manifest__.py": '{"name": "Bad"}', "broken.py": "def x(:\n", "py2.py": "print 'x'\n", "binary.py": b"\xff\xfe\x00",
            "broken.xml": "<odoo><record></odoo>", "empty.xml": "", "empty.py": "", "empty.csv": "", "big.js": "//" + "x" * (2 * 1024 * 1024 + 1)})
        self.assertEqual({file for file, _reason in scanner.unread},
                         {"broken.py", "py2.py", "binary.py", "broken.xml", "empty.xml", "big.js"})
        self.assertIsNone(read_manifest(os.path.join(self.folder, "nothing")))

    def test_loose_code(self):
        scanner = ModuleScanner([r for r in self.rules if not r["series"] or r["series"] in ("19", "20")], Removed("18", "20"))
        scanner.scan_code("Server action: A", "for line in records:\n    line.write({'tax_id': 1})\n    x = line.tax_id\nrecord.product_uom", "sale.order.line")
        scanner.scan_arch("View: V", "<list><field name='tax_id'/><group/></list>", "sale.order.line", "web.not_removed")
        details = [(f["file"], f["line"], f["detail"]) for f in scanner.result()]
        self.assertIn(("Server action: A", 4, "sale.order.line.product_uom"), details)
        self.assertIn(("View: V", 1, "sale.order.line.tax_id"), details)
