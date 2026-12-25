# Upgrade Readiness Check

Know what will break before you upgrade Odoo. Free, LGPL-3, for Odoo 17, 18, 19 and 20, Community and Enterprise.
Published by [Scidecs](https://www.scidecs.com).

An administrator runs a scan and gets a report: what is custom in this database, which lines of custom code a newer
Odoo version is known to break, what to use instead, and a rough size of the work. The report can be printed as a PDF.

## Use

1. Install the app and open **Upgrade Check > Scans**. Only administrators (*Settings* group) see it.
2. Click **New**, choose the version to upgrade to, and click **Run Scan**.
3. Read the summary, then the tabs: findings with file and line, modules by type, customisations made on the screen,
   the largest tables, and how the effort was worked out.
4. Correct the type of a module if the app guessed wrong. The choice is remembered for the next scan.
5. Click **Print Report** for the PDF.

A scan works for up to 30 seconds per click. If custom code is left after that, click **Continue Scan**.

## What it checks

| Area | How |
|---|---|
| Modules | Sorted into Odoo standard, Studio, OCA, other vendor and custom, from the module's folder, author, website and licence |
| Custom, OCA and vendor code | Python, XML, CSV, JavaScript and manifests are read as text and compared with the rules below |
| Studio and manual changes | Custom models and fields, server and scheduled actions with code, views added or edited in the database. The code of actions, computed fields and added views is checked with the same rules. An edited view of a module is listed, not checked |
| Data volume | The largest tables, by PostgreSQL's own row estimate and size on disk |
| Server | Python and PostgreSQL versions against the target's stated minimum |

A module that is installed but has no folder on the server is reported as missing. Nothing is guessed about it.

### Read only

The scan writes only to its own tables. Custom code is parsed (`ast` for Python, `lxml` without entities or network for
XML), never imported or run.

## Rules are data

* `data/upgrade.check.rule.csv`: 58 rules with the version that brought the change, severity, points, pattern, the
  reason, the fix and the evidence. Switch rules off under **Upgrade Check > What Is Checked**.
* `data/catalogue.json`: names that Odoo Community itself no longer has in 19 and in 20 (modules, models, fields,
  methods, Python names, JavaScript files, asset bundles, external IDs), generated from Odoo's source code.

Both can be checked again against local Odoo sources:

```
python scripts/verify_rules.py 18=/src/odoo18 19=/src/odoo19 20=/src/odoo20
python scripts/build_catalogue.py 18=/src/odoo18:/venv18/bin/python 19=/src/odoo19:/venv/bin/python 20=/src/odoo20:/venv/bin/python
```

`verify_rules.py` looks up every claim in the `evidence` column (text that must, or must not, be in a file of a given version).

## Severity and effort

**Breaks** means Odoo stops, refuses or ignores the code in the target version. **Review** means it still works with a warning, or
that a person has to decide.

| Counted | Points |
|---|---|
| Finding in own code | the rule's points (1 to 5), plus 1 for each further file of the same module, at most 10 more |
| Custom module | 2 |
| OCA or vendor module | 1 |
| Module missing on the server | 5 |
| Installed Odoo module that the target no longer has | 2 |
| Custom model | 2 |
| Custom field | 0.1 |
| Action with code | 1 |
| Added or edited view | 0.2 |
| Large table (1 million rows or 1 GB) | 2 |

Each row is rounded up to a whole point.

Bands: Small up to 20, Medium up to 60, Large up to 150, Very large above. The points and bands are our own rule of thumb.
They have not been measured against real projects and are not a price or a duration. OCA and vendor findings are listed but not
counted, because their publisher normally ships the new version.

## Limits

* It is a text check. A clean report does not prove that a module works in the new version; test the upgrade on a copy.
* Removed names come from Odoo **Community**. Names removed from Enterprise modules are not known to the app.
* For the step from 17 to 18 there are hand-written rules only. They were checked against the 18 source, not
  the 17 source. There is no list of names removed in 18.
* Not checked: SCSS, bundled libraries, minified files, migration scripts, templates written inside JavaScript, code in documents or data records other than views, renamed
  names that are built at run time, and changed behaviour behind an unchanged name.
* Code that supports two versions at once can be listed although it is correct.
* Row counts are PostgreSQL's estimates.
* Odoo Online cannot install custom modules, so this app cannot run there.
* Tested with example modules and Odoo's own source code. Not yet tested on a customer's production database, a database with
  real Studio changes, or Odoo.sh.

## Development

The source tree is in Odoo 19 form. `python scripts/make_series.py <17|18|19|20> <dest>` writes the tree for one version. Tests:
`odoo-bin -d test -i scidecs_upgrade_check --test-tags /scidecs_upgrade_check --stop-after-init`.

## Usage reporting and update alerts

The app checks once a day for updates and critical fixes and shows them in *Upgrade Check > Updates & Alerts*. The daily report
contains an install ID, the Odoo address, company names and country, Odoo and app versions, user counts,
record counts for this app and an alert contact if you entered one. Never module source code, file paths, model or field names, or any business data.
Turn it off on the same screen. After an install or upgrade from Apps, an administrator is asked once for an email or phone number
for update alerts and set-up help. *Skip* sends no contact details and is not asked again. Each administrator gets one to-do per new version, removed after the upgrade.

## Help

Scidecs helps with Odoo upgrades: hello@scidecs.com, WhatsApp +91 80951 95951, www.scidecs.com/contact.
