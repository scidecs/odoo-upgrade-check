# -*- coding: utf-8 -*-
{
    "name": "Upgrade Readiness Check",
    "summary": "Know what will break before you upgrade Odoo",
    "description": """
Upgrade Readiness Check
=======================
Know what will break before you upgrade Odoo. Free, for Odoo 17, 18, 19 and 20, Community and Enterprise.

Run a scan and get a report: installed modules by type, code that will break with file, line and fix,
Studio and other customisations, large tables, and an effort band with its calculation. Printable as PDF.
Read only: it never runs module code and changes nothing outside its own report.
""",
    "version": "17.0.1.0.0",
    "category": "Extra Tools",
    "author": "Scidecs",
    "maintainer": "Scidecs",
    "website": "https://www.scidecs.com/contact?source=odoo-store-upgrade-check",
    "support": "hello@scidecs.com",
    "license": "LGPL-3",
    "depends": ["base", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "security/ir_rule_data.xml",
        "data/upgrade.check.rule.csv",
        "report/upgrade_check_report.xml",
        "views/upgrade_check_views.xml",
        "views/menus.xml",
        "data/scidecs_usage_data.xml",
    ],
    "images": ["static/description/cover.png"],
    "application": True,
    "installable": True,
    "auto_install": False,
}
