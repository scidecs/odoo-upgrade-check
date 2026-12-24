#!/usr/bin/env python3
"""List the public names of one Odoo series' framework as JSON. Used by build_catalogue.py.

Runs with that series' own Python and source: PYTHONPATH=<odoo source> <python> core_names.py <out.json> [<old.json>]
With <old.json>, names that a plain listing misses (lazy attributes) are looked up one by one.
"""
import importlib
import json
import pkgutil
import sys
import warnings

warnings.simplefilter("ignore")
import odoo  # noqa: E402
import odoo.api  # noqa: E402
import odoo.http  # noqa: E402
import odoo.models  # noqa: E402
import odoo.sql_db  # noqa: E402
import odoo.tools  # noqa: E402

names = """odoo odoo.api odoo.conf odoo.exceptions odoo.fields odoo.http odoo.loglevels odoo.models odoo.modules
odoo.modules.module odoo.modules.registry odoo.netsvc odoo.osv odoo.osv.expression odoo.osv.query odoo.release
odoo.service odoo.service.common odoo.service.db odoo.service.model odoo.service.security odoo.sql_db odoo.tests
odoo.tests.common odoo.tools""".split()
names += [m.name for m in pkgutil.iter_modules(odoo.tools.__path__, "odoo.tools.")]
old = json.load(open(sys.argv[2])) if len(sys.argv) > 2 else {}
out = {}
for name in names + [n for n in old if n.startswith("odoo") and n not in names]:
    try:
        module = importlib.import_module(name)
    except Exception:
        continue
    out[name] = {x for x in dir(module) if not x.startswith("_")}
    for extra in set(old.get(name, ())) - out[name]:
        try:
            getattr(module, extra)
        except Exception:
            try:
                importlib.import_module("%s.%s" % (name, extra))
            except Exception:
                continue
        out[name].add(extra)
out["BaseModel"] = {x for x in dir(odoo.models.BaseModel) if not x.startswith("__")}
json.dump({k: sorted(v) for k, v in out.items()}, open(sys.argv[1], "w"))
