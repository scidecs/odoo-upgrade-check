# -*- coding: utf-8 -*-
"""Small module folders written to a temporary place: one written for Odoo 17/18, one already for Odoo 20."""
import os

OLD_MODULE = {
    "__manifest__.py": """{
    "name": "Old Module", "version": "17.0.1.0.0", "author": "Our IT", "depends": ["hr_contract", "sale"],
    "data": ["security/ir.model.access.csv", "views/views.xml"],
    "assets": {"web_editor.assets_wysiwyg": ["old_module/static/src/js/x.js"]},
}""",
    "__init__.py": "from . import models\n",
    "models.py": '''
import decorator
import xlwt
from odoo import api, fields, models, registry
from odoo.osv import expression
from odoo.tools import ormcache, ustr


class Contract(models.Model):
    _inherit = "hr.contract"


class SaleOrder(models.Model):
    _inherit = "sale.order"
    _sql_constraints = [("ref_unique", "unique(client_order_ref)", "Taken")]

    margin_total = fields.Float(group_operator="sum")
    package_id = fields.Many2one("stock.quant.package", auto_join=True)

    @api.returns("self")
    def _cart_update(self, *args, **kwargs):
        self.check_access_rights("write")
        self._check_recursion()
        self._cr.execute("SELECT 1")
        self._where_calc([])
        self.clear_caches()
        self.env.registry.clear_cache()
        self.env.cr.split_for_in_conditions([1])
        self.env["ir.config_parameter"].sudo().get_param("x")
        self.env["res.users"].search([("groups_id", "=", 1)])
        self.read_group([], ["amount_total"], ["partner_id"])
        self.toggle_active()
        self._show_cancel_wizard()
        if self.env.user.has_group("sale.group_warning_sale"):
            return expression.AND([[], []])
        return super()._cart_update(*args, **kwargs)

    def _create_order_from_attachment(self):
        return True

    def toggle_active(self):
        return True
''',
    "controllers.py": "from odoo import http\n\n\nclass C(http.Controller):\n    @http.route('/x', type='json', auth='user')\n    def x(self):\n        return {}\n",
    "security/ir.model.access.csv": "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n",
    "views/views.xml": """<odoo>
    <record id="rule" model="ir.rule"><field name="name">Own</field></record>
    <record id="file" model="ir.attachment"><field name="datas" type="base64" file="old_module/x.png"/></record>
    <record id="user" model="res.users"><field name="groups_id" eval="[]"/></record>
    <record id="list" model="ir.ui.view">
        <field name="model">sale.order.line</field>
        <field name="arch" type="xml"><tree><field name="tax_id"/><button name="toggle_active" icon="fa-check"/></tree></field>
    </record>
    <record id="inherit" model="ir.ui.view">
        <field name="model">sale.order</field>
        <field name="inherit_id" ref="hr_contract.hr_contract_view_form"/>
        <field name="arch" type="xml"><xpath expr="//tree/field[@name='name']" position="after"/></field>
    </record>
    <record id="search" model="ir.ui.view">
        <field name="model">sale.order</field>
        <field name="arch" type="xml"><search><filter name="d" date="date_order" start_month="-2"/><group expand="0" string="Group"/></search></field>
    </record>
    <record id="cron" model="ir.cron"><field name="numbercall">-1</field></record>
    <record id="kanban" model="ir.ui.view">
        <field name="model">sale.order</field>
        <field name="arch" type="xml"><kanban><templates><t t-name="kanban-box"/></templates></kanban></field>
    </record>
    <record id="form" model="ir.ui.view">
        <field name="model">sale.order</field>
        <field name="arch" type="xml"><form><div class="oe_chatter"/></form></field>
    </record>
    <record id="action" model="ir.actions.act_window"><field name="res_model">sale.order</field><field name="view_mode">tree,form</field></record>
    <template id="doc"><span t-esc="o.name"/></template>
</odoo>""",
    "static/src/js/x.js": """// import { useState } from "@odoo/owl";
import { Component, useState } from "@odoo/owl";
import publicWidget from "@web/legacy/js/public/public_widget";
export class X extends Component {
    static props = ["*"];
    go() { return $(".x").hide(); }
}
""",
    "static/src/xml/x.xml": '<templates><t t-name="X"><i class="fa fa-star" t-if="state.on"/><input t-model="state.v"/></t></templates>',
}

NEW_MODULE = {
    "__manifest__.py": '{"name": "New Module", "version": "20.0.1.0.0", "author": "Our IT", "depends": ["sale"], '
                       '"data": ["security/ir.access.csv", "views/views.xml"]}',
    "__init__.py": "from . import models\n",
    "models.py": '''
from odoo import api, fields, models
from odoo.fields import Domain

try:
    from odoo.osv import expression  # older series
except ImportError:
    expression = None


class SaleOrder(models.Model):
    _inherit = "sale.order"
    _ref_unique = models.Constraint("unique(client_order_ref)", "Taken")

    tax_id = fields.Many2one("account.tax")
    margin_total = fields.Float(aggregator="sum")

    def action_go(self):
        self.check_access("write")
        self.tax_id = False
        self.env["ir.config_parameter"].sudo().get_str("x")
        return self._read_group(Domain.AND([[], []]), ["partner_id"], ["amount_total:sum"])
''',
    "security/ir.access.csv": "id,name,model_id,group_id/id,operation,domain\n",
    "views/views.xml": """<odoo><record id="list" model="ir.ui.view">
        <field name="model">sale.order.line</field>
        <field name="arch" type="xml"><list><field name="tax_ids"/><field name="order_id"><form><field name="tax_id"/></form></field></list></field>
    </record><template id="doc"><span t-out="o.name"/></template></odoo>""",
    "static/src/js/x.js": 'import { Component, proxy, useProps } from "@odoo/owl";\nexport class X extends Component { props = useProps({}); }\n',
    "static/src/xml/x.xml": '<templates><t t-name="X"><i class="oi" data-icon="star" t-if="this.state.on"/></t></templates>',
}


def write_module(folder, name, files):
    path = os.path.join(folder, name)
    for rel, content in files.items():
        full = os.path.join(path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(content if isinstance(content, bytes) else content.encode())
    return path
