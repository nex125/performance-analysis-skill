---
name: performance-report
description: Build the HTML performance report for one app (Mine 3, Avablox, Carbox) from Adjust, covering spend, trials, conversions, remaining potential and outlook by network, campaign and creative. Use when asked for a performance, UA, marketing or creative report, or for how an app's ads did over some dates.
---

# Performance report

## Steps

1. Work out the app and, if given, the dates. If the app could be the iOS or the Android one (Avablox), ask the user which before running.
2. From the user's working folder, run the script in this skill's folder:

   ```
   python3 <this skill's folder>/scripts/build_report.py --app "Avablox iOS"
   python3 <this skill's folder>/scripts/build_report.py --app "Avablox iOS" --from 2026-11-25 --to 2026-12-01
   ```

3. Give the user the HTML file it wrote. Summarise from the numbers the script printed; do not recalculate anything by hand.

## Personal settings

When the user wants a different target or period, do not edit the plugin:

- For one run: `--target-cpa 30`, `--days 14`.
- Lasting: `marketing-analysis.config.json` in their working folder, holding only what differs:

  ```json
  { "defaultDays": 14, "apps": [ { "name": "Avablox", "targetCpa": 30 } ] }
  ```

Mention any note the script prints when you hand over the report.

## Network

The script needs internet access to UATools, Adjust, Creative Hub (Supabase), Mintegral and the Google Ads hooks (Make). If it stops with "could not reach", tell the user to allow network access for code execution in Claude's settings, then run it again.

## Credentials

Credentials come from UATools. On a computer that is not approved yet, the script prints an approval link and a code and exits with code 3. Show the user the link and the code, wait until they say they approved it, then run the same command again. Do not open or approve the link yourself.

Never print, log or paste credentials or the contents of `.marketing-analysis/`. If the script says a credential is missing, tell the user which names to add in UATools under Debug > Plugin Credentials.

Creative Hub is read-only: never write to it.

## Rules

Read `references/rules.md` before interpreting a report, answering questions about its numbers, or changing the script. A different report type is a new skill, not a change to this one.
