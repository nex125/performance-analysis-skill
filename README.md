# Marketing Analysis

A plugin that builds per-app performance reports from Adjust: spend, trials, conversions, remaining potential and outlook by network, campaign and creative, as one self-contained HTML page.

## Use it

Ask for a report in plain words, for example "Avablox performance report for last week", or run the script yourself:

```
python3 skills/performance-report/scripts/build_report.py --app "Avablox iOS"
python3 skills/performance-report/scripts/build_report.py --app "Mine 3" --from 2026-11-25 --to 2026-12-01
```

The report is written to `reports/<app>-<from>_<to>.html`. Without dates it covers the latest 7 complete UTC days.

## Set up

1. Python 3.9 or newer. Nothing else to install.
2. Credentials come from UATools. The first time you build a report on a computer, you get a link: open it, sign in with Google, check the code matches, and approve. Then ask for the report again. Nothing else to set up.

For development you can skip UATools by setting the names listed in `.env.example` in your environment or in `.env` (copy `.env.example`). `.env` is ignored by git; never commit it.

## Install as a plugin

Claude Code:

```
claude plugin marketplace add nex125/performance-analysis-skill
claude plugin install marketing-analysis@kichdev-marketing
```

Claude desktop app: Customize > Plugins, then add the repository `https://github.com/nex125/performance-analysis-skill`.

Other agents: point them at `skills/performance-report/SKILL.md`.

## Layout

```
.claude-plugin/              plugin and marketplace manifests
skills/performance-report/
  SKILL.md                   when to use it and the steps
  references/rules.md        reporting rules
  references/config.json     apps, target CPA, network weights, creative dimensions
  scripts/build_report.py    pull from Adjust, allocate Organic, fill the template
  assets/report-template.html
```

## Settings

For everyone: edit `skills/performance-report/references/config.json` and push.

Just for you, surviving plugin updates: create `marketing-analysis.config.json` in the folder you run reports from, with only what differs:

```json
{ "defaultDays": 14, "apps": [ { "name": "Avablox", "targetCpa": 30 } ] }
```

It can change an app's `targetCpa`, `trialDays` or `googleAdsAccounts`, add an app, and set `defaultDays`. For a single run use `--target-cpa 30` or `--days 14`. Network weights and metric definitions are shared and cannot be overridden.
