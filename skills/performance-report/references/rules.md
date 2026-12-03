# Reporting rules

The decisions behind `scripts/build_report.py`.

## Credentials and APIs

- Credentials come from UATools (environment or a local `.env` for development); never print them, and use each network's credentials only for that network's API.
- Docs: [Adjust Report Service API](https://dev.adjust.com/en/api/rs-api), [Mintegral API Integration](https://helpcenter.mintegral.com/en/docs/api-integration)
- Adjust is the sole reporting source. Call a network API (e.g. Mintegral) only to check campaign state (deleted creative, blacklisted subsource), and only if that network appears in Adjust.

## Apps

Apps, Adjust app tokens, trial length and target CPA (trial conversion) live in `config.json`. These identifiers are not secrets. A personal `marketing-analysis.config.json` may change target CPA, trial length, the app list and the default period length; nothing else.

## Reporting defaults

- Daily granularity, `utc_offset=+00:00`. Default period: latest 7 complete UTC days, excluding today.
- Use daily install cohorts with events measured in the cohort window; calendar-day totals only when requested or labeled as a diagnostic.
- Adjust query params: `ad_spend_mode=network`, `attribution_source=first`, `reattributed=all`, `cohort_maturity=immature`.
- Metrics: `cost` (spend), `installs`, `trial_started_d0_conversions_cohort` (trials), `trial_converted_w0_conversions_cohort` (converted), `trial_renewal_cancelled_w0_conversions_cohort` (cancelled), `billing_issue_detected_w0_conversions_cohort` (billing issues).
- Network dimension: `channel`.
- Include every cohort and treat mature and immature ones the same. Say once, at the top of the report, if the selected dates are immature; no maturity labels elsewhere.
- One report per app, saved as HTML in `reports/` of the working folder.
- List every row with spend above $0; no cut-offs.

## Organic allocation

- Genuine organic is negligible; treat Adjust `Organic` as unattributed paid traffic.
- Per app and day, split Organic installs and event counts among networks with spend above $0 that day, using baseline weights `Google Ads` 70, `Mintegral` 10, `Facebook` 10, `TikTok for Business` 10, renormalized over the eligible networks (`Google Ads` and `Mintegral` alone get 70/80 and 10/80). Do not invent other destinations or weights.
- Whole counts only: round down, then add the leftover to the eligible network with the highest baseline weight.
- Modeled total = Adjust count + allocated share for the same app, day, window, and filters. Modeled cost metrics = existing spend / modeled count.
- Keep the original Adjust value and show the allocated part, labeled as modeled: `Google Ads purchases: 120, including 20 allocated from Organic`.
- Allocation is network-level only; never assign it to a campaign, creative or subsource.

## Creative analysis

- One Adjust request per network (`channel`), with these creative dimensions and no others (plus `day`):
  - `Google Ads`: `campaign_network,adgroup_network`
  - `Mintegral`: `campaign_network,creative`
  - `Facebook`, `TikTok for Business`: `campaign_network,adgroup_network,creative`
- Keep app, network, and campaign context and sample size in view. Never infer asset-level performance from campaign totals.

## Creative Hub mapping

- Creative Hub (Supabase) is the reference list of creatives and is required: a report is not built without it. Read only; never write to it.
- Match order: a manual match stored in the Hub (`creative_adjust_spend.match_kind = manual`), then number + keyword in the same app, then in another app only when exactly one other app has it. Never match on the number alone; numbers are reused within an app.

## Creative status

- Mintegral and Google Ads rows show whether the creative is still live in that campaign. Compare the network's names to Creative Hub names, not to Adjust names. Read only.
- Mintegral: `Removed` wins over `Campaign stopped`.
- Google Ads: one request per account, only for the accounts listed for the app in `config.json`, so the hook is not run needlessly. The ad group's own state wins over the campaign's.
- Google Ads changes: the change-log hook (`change_event`), same accounts, last 30 days only (Google's limit). Shown per campaign and day under its spend chart, dated in the account's time zone, amounts in the account's currency (not converted to dollars). Skip audience and bid-modifier changes, and settings created with a campaign or ad group. A failed hook adds a note, not an error.

## Remaining potential

- At network, campaign and creative level, show spend, trials, converted, cancelled, billing issues, and remaining.
- Remaining = trials - converted - cancelled - billing issues, never below 0. Compute it per cohort day, then sum the days.
- Assume all remaining convert and compare the resulting CPA with the app's target.
- Outlook: `On target` (CPA so far at or below target); `Open: needs N of M remaining`; `Poor: best case misses target`.
- Example: $144.27 spend, 10 trials, 0 converted, 5 cancelled, 2 billing issues leave 3 remaining; best-case CPA is $48.09, above the $41 target. Reaching target needs 4 conversions, so a billing issue recovery too. Outlook: `Poor: best case misses target`.
