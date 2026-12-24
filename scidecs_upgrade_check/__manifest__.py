# -*- coding: utf-8 -*-
{
    "name": "Upgrade Readiness Check",
    "summary": "Know what will break before you upgrade Odoo",
    "description": """
Upgrade Readiness Check
=======================
Know what will break before you upgrade Odoo. Free, for Odoo 18, 19 and 20, Community and Enterprise.
""",
    "version": "19.0.1.0.0",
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
        "views/menus.xml",
        "data/scidecs_usage_data.xml",
    ],
    "images": ["static/description/cover.png"],
    "application": True,
    "installable": True,
    "auto_install": False,
}
