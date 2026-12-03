#!/usr/bin/env python3
"""Build the HTML performance report for one app from the Adjust Report Service.

Implements references/rules.md. Standard library only.
Credentials and private addresses come from the environment or .env when set,
otherwise from UATools after a one-time approval link. They are never printed or written to disk.
"""
import argparse
import base64
import collections
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
CONFIG = SKILL / "references" / "config.json"
TEMPLATE = SKILL / "assets" / "report-template.html"
OVERRIDE_FILE = "marketing-analysis.config.json"  # optional, in the working folder
PERSONAL_APP_FIELDS = ("targetCpa", "trialDays", "adjustToken", "appStoreId", "googleAdsAccounts")
ORGANIC = "Organic"
REQUIRED_CREDENTIALS = ("ADJUST_API_TOKEN", "CREATIVE_HUB_SUPABASE_URL", "CREATIVE_HUB_SUPABASE_SERVICE_ROLE_KEY")
MINTEGRAL_CREDENTIALS = ("MINTEGRAL_ACCESS_KEY", "MINTEGRAL_API_KEY")   # needed when the report has Mintegral spend
MINTEGRAL = "Mintegral"
GOOGLE_ADS = "Google Ads"
GOOGLE_ADS_CREDENTIALS = ("GOOGLE_ADS_HOOK_URL", "GOOGLE_ADS_HOOK_KEY")                     # needed when the report has Google Ads spend
GOOGLE_ADS_CHANGELOG = "GOOGLE_ADS_CHANGELOG_HOOK_URL"   # optional: without it the report has no change list
CHANGE_DAYS = 30                                         # Google keeps change events this many days
APPROVAL_NEEDED = 3   # exit code: an approval link was printed; run again after approving

# report field -> Adjust metric
METRICS = {
    "installs": "installs",
    "trials": "trial_started_d0_conversions_cohort",
    "converted": "trial_converted_w0_conversions_cohort",
    "cancelled": "trial_renewal_cancelled_w0_conversions_cohort",
    "billing": "billing_issue_detected_w0_conversions_cohort",
}
COUNTS = list(METRICS)


def die(message):
    print("error: " + message, file=sys.stderr)
    sys.exit(1)


def load_env_file(path):
    """Read KEY=VALUE lines; values already in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def norm(name):
    return re.sub(r"[^a-z0-9]+", "", str(name).lower())


def resolve_app(apps, text):
    """Find an app by name, alias or Adjust token. Returns (app, unclear).

    `unclear` lists the choices when the name fits both an iOS and an Android app
    ("Avablox" with "Avablox Android" in the config); say "Avablox iOS" to pick the first.
    """
    want = norm(text)
    def names(a):
        return [norm(a["name"])] + [norm(x) for x in a.get("aliases") or []] + [a["adjustToken"].lower()]
    exact = next((a for a in apps if want in names(a)), None)
    if exact:
        siblings = [a for a in apps if a is not exact and any(n in (want + "android", want + "ios") for n in names(a))]
        if siblings:
            return None, [exact["name"] + " iOS"] + [a["name"] for a in siblings]
        return exact, []
    if want.endswith("ios"):
        base = next((a for a in apps if want[:-3] in names(a)), None)
        if base:
            return base, []
    return None, []


def apply_overrides(config, override, source):
    """Lay a teammate's personal settings over the shared config.

    Personal: per-app target CPA and trial length, extra apps, defaultDays.
    Shared and never overridden: network weights, creative dimensions, metrics.
    Returns notes to print.
    """
    notes = []
    if not isinstance(override, dict):
        die(f"{source}: expected a JSON object")
    for key in override:
        if key not in ("apps", "defaultDays"):
            notes.append(f"{source}: '{key}' is shared by the whole team and was ignored")
    if "defaultDays" in override:
        days = override["defaultDays"]
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 90:
            die(f"{source}: defaultDays must be a whole number from 1 to 90")
        config["defaultDays"] = days
    for item in override.get("apps", []):
        if not isinstance(item, dict) or not item.get("name"):
            die(f"{source}: every app needs a name")
        for field in ("targetCpa", "trialDays"):
            if field in item and not (isinstance(item[field], (int, float)) and not isinstance(item[field], bool) and item[field] > 0):
                die(f"{source}: {field} for {item['name']} must be a positive number")
        if "googleAdsAccounts" in item:
            accounts = item["googleAdsAccounts"]
            known = {a.lower(): a for a in config.get("googleAdsAccounts", [])}
            if not isinstance(accounts, list) or any(str(a).lower() not in known for a in accounts):
                die(f"{source}: googleAdsAccounts for {item['name']} must be a list from: {', '.join(known.values())}")
            item = dict(item, googleAdsAccounts=[known[str(a).lower()] for a in accounts])
        existing = next((a for a in config["apps"] if norm(a["name"]) == norm(item["name"])), None)
        if existing:
            for field in PERSONAL_APP_FIELDS:
                if field in item and item[field] != existing.get(field):
                    notes.append(f"{existing['name']}: {field} {existing.get(field)} -> {item[field]} ({source})")
                    existing[field] = item[field]
        else:
            missing = [k for k in ("adjustToken", "trialDays", "targetCpa") if k not in item]
            if missing:
                die(f"{source}: new app {item['name']} needs {', '.join(missing)}")
            config["apps"].append({k: item[k] for k in ("name",) + PERSONAL_APP_FIELDS if k in item})
            notes.append(f"{item['name']}: added from {source}")
    return notes


_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"


def creative_key(name):
    """Reduce a creative name to (number, keyword), or None when it has no leading number.

    '215_Collection_22Nov' and '215_Collection_1920x1080' both give (215, 'collection').
    The number alone is never enough: numbers are reused within an app.
    """
    s = re.sub(r"\.(mp4|mov|png|jpe?g|gif)$", "", str(name).strip(), flags=re.I)
    s = re.sub(r"\s*\(\d+\)\s*$", "", s)               # trailing network id
    s = re.sub(r"\s*-\s*Copy$", "", s, flags=re.I)
    s = re.sub(r"[_ ]\d{3,4}x\d{3,4}$", "", s)            # resolution
    s = re.sub(rf"[_ ]\d{{1,2}}(?:{_MONTHS})$", "", s, flags=re.I)  # launch date
    m = re.match(r"^(\d+)[_ ]+(.+)$", s)
    if not m:
        return None
    keyword = re.sub(r"[^a-z0-9]+", "", m.group(2).lower())
    return (int(m.group(1)), keyword) if keyword else None


def adjust_creative_name(unit):
    """The creative's own name inside an Adjust row label."""
    s = unit.split(" · ")[-1]                              # 'ad set · ad name' -> ad name
    if "=" in s:                                           # Mintegral: prefix=NAME=endcard=
        parts = s.split("=")
        s = parts[1] if len(parts) > 1 else s
    return s


def strip_id(name):
    return re.sub(r"\s*\(\d+\)\s*$", "", str(name)).strip()


class CreativeHub:
    """Read-only access to Creative Hub (Supabase). Only GET requests are ever sent."""

    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def rows(self, table, query):
        out, offset = [], 0
        while True:
            request = urllib.request.Request(
                f"{self.url}/rest/v1/{table}?{query}&limit=1000&offset={offset}",
                headers={"apikey": self.key, "Authorization": "Bearer " + self.key},
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                page = json.load(response)
            out += page
            if len(page) < 1000:
                return out
            offset += 1000


def merge_by_hub(hub, app_token, creatives):
    """Rename creative rows to their Creative Hub name and merge rows of the same creative.

    The report structure is unchanged: rows are merged only inside their own network and
    campaign. A mapped row gets the Hub name as `unit` and the raw Adjust names as `aliases`;
    a row that matches nothing keeps its Adjust name.
    Order: a manual match recorded in the Hub, then number+keyword in the same app,
    then number+keyword in another app when exactly one other app has it.
    Returns (creatives, stats). Stops the run when the app is not in the Hub.
    """
    apps = hub.rows("apps", "select=id,name,adjust_app_tokens")
    own = next((a for a in apps if app_token in (a.get("adjust_app_tokens") or [])), None)
    if not own:
        die("Creative Hub has no app with this app's Adjust token. Add the token to the app in Creative Hub.")
    app_names = {a["id"]: a["name"] for a in apps}
    all_creatives = hub.rows("creatives", "select=id,name,app_id,status,is_archived")
    by_id = {c["id"]: c for c in all_creatives}
    rank = {"in_testing": 0, "paused": 1, "finished": 2, "draft": 3}
    keys = collections.defaultdict(dict)                   # app id -> key -> creative
    for c in all_creatives:
        key = creative_key(c["name"])
        if not key:
            continue
        current = keys[c["app_id"]].get(key)
        if current is None or (c["is_archived"], rank.get(c["status"], 9)) < (current["is_archived"], rank.get(current["status"], 9)):
            keys[c["app_id"]][key] = c
    manual = {}
    query = "select=adjust_creative,creative_id&match_kind=eq.manual&adjust_app_token=eq." + urllib.parse.quote(app_token)
    for m in hub.rows("creative_adjust_spend", query):
        if m.get("creative_id") in by_id:
            manual[strip_id(m["adjust_creative"])] = by_id[m["creative_id"]]

    stats = {"hubApp": own["name"], "rows": 0, "mapped": 0, "creatives": set(), "unmatchedRows": 0, "unmatchedSpend": 0.0,
             "archived": {}}
    result = []
    for block in creatives:
        merged, order = {}, []
        for row in block["rows"]:
            stats["rows"] += 1
            name = adjust_creative_name(row["unit"])
            hit = manual.get(strip_id(name)) or manual.get(strip_id(row["unit"]))
            if not hit:
                key = creative_key(name)
                if key:
                    hit = keys[own["id"]].get(key)
                    if not hit:
                        others = [k[key] for aid, k in keys.items() if aid != own["id"] and key in k]
                        if len(others) == 1:
                            hit = others[0]
            if not hit:
                stats["unmatchedRows"] += 1
                stats["unmatchedSpend"] += row["spend"]
                slot = ("raw", row["campaign"], row["unit"])
                merged[slot] = dict(row)
                order.append(slot)
                continue
            stats["mapped"] += 1
            stats["creatives"].add(hit["id"])
            if hit["is_archived"]:
                stats["archived"][hit["id"]] = stats["archived"].get(hit["id"], 0.0) + row["spend"]
            slot = ("hub", row["campaign"], hit["id"])
            item = merged.get(slot)
            if item is None:
                item = merged[slot] = {"campaign": row["campaign"], "unit": hit["name"], "aliases": [], "spend": 0.0,
                                       **{f: 0 for f in COUNTS}, "remaining": 0, "dailySpend": [0.0] * len(row["dailySpend"])}
                order.append(slot)
            if row["unit"] not in item["aliases"]:
                item["aliases"].append(row["unit"])            # rows arrive sorted by spend
            item["spend"] += row["spend"]
            for f in COUNTS + ["remaining"]:
                item[f] += row[f]
            item["dailySpend"] = [a + b for a, b in zip(item["dailySpend"], row["dailySpend"])]
        rows = [merged[slot] for slot in order]
        for r in rows:
            r["spend"] = round(r["spend"], 2)
            r["dailySpend"] = [round(v, 2) for v in r["dailySpend"]]
        rows.sort(key=lambda r: -r["spend"])
        result.append({"network": block["network"], "unitLabel": block["unitLabel"], "rows": rows})
    return result, stats


class MintegralApi:
    """Read-only access to the Mintegral advertiser API. Only GET requests are ever sent."""

    def __init__(self, base_url, access_key, api_key):
        self.base_url, self.access_key, self.api_key = base_url.rstrip("/"), access_key, api_key

    def rows(self, path, **params):
        out, page = [], 1
        while True:
            timestamp = str(int(time.time()))
            md5 = lambda text: hashlib.md5(text.encode()).hexdigest()
            query = urllib.parse.urlencode(dict(params, page=page, limit=50))
            request = urllib.request.Request(f"{self.base_url}{path}?{query}", headers={
                "access-key": self.access_key, "timestamp": timestamp, "token": md5(self.api_key + md5(timestamp)),
                "User-Agent": "marketing-analysis-plugin", "Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.load(response)
            if payload.get("code") != 200:
                die(f"Mintegral refused {path}: {payload.get('msg') or payload.get('code')}. Check MINTEGRAL_ACCESS_KEY and MINTEGRAL_API_KEY.")
            data = payload.get("data") or {}
            page_rows = data.get("list") or []
            out += page_rows
            if not page_rows or len(out) >= data.get("total", 0):
                return out
            page += 1


OFFER_STATES = {"RUNNING": None, "STOPPED": "Campaign stopped", "PENDING": "Campaign pending"}


def mintegral_status(offer_status, hub_key, in_offer):
    """Status of one Creative Hub creative in one Mintegral campaign.

    in_offer maps the Hub key of every file in the campaign's creative sets to its review status
    (1 = approved). A creative taken out of the campaign is 'Removed' even if the campaign stopped later.
    """
    if hub_key is None:
        return "N/A"                       # not a Creative Hub creative: icons, 'Others', unmapped names
    if offer_status is None:
        return "Campaign not found"
    if hub_key not in in_offer:
        return "Removed"
    if in_offer[hub_key] != 1:
        return "Not approved"
    if offer_status in OFFER_STATES:
        return OFFER_STATES[offer_status] or "Live"
    return "Campaign out of budget"        # OVER_CAP, OVER_DAILY_CAP, PARTIALLY_OVER_CAP, INSUFFICIENT_ACCOUNT_BALANCE


def add_mintegral_status(api, block):
    """Set `status` on every row of the Mintegral block by comparing Mintegral's files to Creative Hub names."""
    campaigns = {}
    for row in block["rows"]:
        if row["campaign"] not in campaigns:
            offer = next((o for o in api.rows("/open/v1/offers", offer_name=row["campaign"]) if o.get("offer_name") == row["campaign"]), None)
            in_offer = {}
            if offer:
                for creative_set in api.rows("/open/v1/creative_sets", offer_id=offer["offer_id"]):
                    for creative in creative_set.get("creatives") or []:
                        key = creative_key(creative.get("creative_name", ""))
                        if key and (key not in in_offer or creative.get("audit_status") == 1):
                            in_offer[key] = creative.get("audit_status")
            campaigns[row["campaign"]] = (offer.get("status") if offer else None, in_offer)
        offer_status, in_offer = campaigns[row["campaign"]]
        hub_key = creative_key(row["unit"]) if row.get("aliases") else None
        row["status"] = mintegral_status(offer_status, hub_key, in_offer)
    return collections.Counter(row["status"] for row in block["rows"])


class HookError(Exception):
    pass


def make_hook(hook_url, key, account, date_from, date_to, what):
    """POST one account and period to a Make webhook; the JSON list it answers. One request per account."""
    request = urllib.request.Request(
        hook_url, data=json.dumps({"account": account, "startDate": date_from, "endDate": date_to}).encode(), method="POST",
        headers={"x-make-apikey": key, "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "marketing-analysis-plugin"})
    try:
        with urllib.request.urlopen(request, timeout=170) as response:
            payload = json.loads(response.read() or b"[]")
    except urllib.error.HTTPError as e:
        raise HookError(f"the {what} returned HTTP {e.code} for account {account}. Check GOOGLE_ADS_HOOK_KEY.")
    except urllib.error.URLError as e:
        raise HookError(f"could not reach the {what}: {e.reason}")
    except ValueError:
        raise HookError(f"the {what} returned something that is not JSON for account {account}.")
    if not isinstance(payload, list):
        raise HookError(f"the {what} returned no rows list for account {account}.")
    return payload


def google_ads_rows(hook_url, key, account, date_from, date_to):
    """Daily ad group rows of one Google Ads account from the Make webhook."""
    try:
        return make_hook(hook_url, key, account, date_from, date_to, "Google Ads hook")
    except HookError as e:
        die(str(e))


# ---- Google Ads change history ------------------------------------------------------------
# Change events from the change-log hook (Google Ads change_event, flattened by Make), turned into
# short lines per campaign and day. Day = the date part of the change time, in the account's time zone.

_VERB = {"ENABLED": "enabled", "PAUSED": "paused", "REMOVED": "removed"}
_SETTING = {"selectiveOptimization.conversionActions": "conversion actions", "appCampaignSetting.biddingStrategyGoalType": "bidding goal",
            "geoTargetTypeSetting": "location targeting", "networkSettings": "networks", "campaignBudget": "budget link",
            "cpcBidMicros": "CPC bid", "cpmBidMicros": "CPM bid", "targetCpmMicros": "target CPM", "targetCpaMicros": "target CPA"}


def _micros(v):
    return None if v in (None, "") else float(v) / 1e6


def _amount(v):
    return f"{v:,.2f}".replace(".00", "")


def _from_to(label, old, new, fmt):
    if old is None and new is None:
        return f"{label} changed"
    if new is None:
        return f"{label} {fmt(old)} removed"
    if old is None:
        return f"{label} set to {fmt(new)}"
    return f"{label} {fmt(old)} → {fmt(new)}"


def _setting_names(fields):
    names = []
    for f in fields:
        name = _SETTING.get(f) or _SETTING.get(f.split(".")[0]) or re.sub(r"(?<!^)(?=[A-Z])", " ", f.split(".")[-1]).lower()
        if name not in names:
            names.append(name)
    return ", ".join(names)


def change_lines(events):
    """Lines for one campaign and day: campaign changes in time order, then ad group changes grouped by kind.

    Ad groups go by their current name. An ad group created that day shows only as created: its first rename
    and enabling that day are part of setting it up.
    """
    lines, groups = [], collections.OrderedDict()
    currency = next((e["customer_currencyCode"] for e in events if e.get("customer_currencyCode")), "")
    money = lambda v: f"{_amount(v)} {currency}".strip()            # the account's currency, not the report's dollars
    created = {e.get("changeEvent_adGroup") for e in events
               if e.get("changeEvent_changeResourceType") == "AD_GROUP" and e.get("changeEvent_resourceChangeOperation") == "CREATE"}
    def add_group(kind, name):
        groups.setdefault(kind, [])
        if name and name not in groups[kind]:
            groups[kind].append(name)
    for e in sorted(events, key=lambda e: e.get("changeEvent_changeDateTime") or ""):
        kind, op = e.get("changeEvent_changeResourceType"), e.get("changeEvent_resourceChangeOperation")
        fields = [f for f in (e.get("changeEvent_changedFields") or "").split(",") if f]
        old = lambda p: e.get("changeEvent_oldResource_" + p)
        new = lambda p: e.get("changeEvent_newResource_" + p)
        group = e.get("adGroup_name") or new("adGroup_name")
        new_group = e.get("changeEvent_adGroup") in created
        if kind == "CAMPAIGN" and op == "CREATE":
            if "Campaign created" not in lines:
                lines.append("Campaign created")
        elif kind == "CAMPAIGN":
            rest = []
            for f in fields:
                if f == "status":
                    lines.append(f"Campaign {_VERB.get(new('campaign_status'), (new('campaign_status') or 'status changed').lower())}")
                elif f == "name":
                    lines.append(f"Campaign renamed from {old('campaign_name')}" if old("campaign_name") else "Campaign renamed")
                elif f == "targetCpa.targetCpaMicros":
                    lines.append(_from_to("Target CPA", _micros(old("campaign_targetCpa_targetCpaMicros")),
                                          _micros(new("campaign_targetCpa_targetCpaMicros")), money))
                elif f == "targetRoas.targetRoas":
                    pct = lambda v: f"{float(v) * 100:.0f}%"
                    lines.append(_from_to("Target ROAS", old("campaign_targetRoas_targetRoas"), new("campaign_targetRoas_targetRoas"), pct))
                else:
                    rest.append(f)
            if rest:
                lines.append("Campaign settings changed: " + _setting_names(rest))
        elif kind == "CAMPAIGN_BUDGET" and op == "UPDATE" and "amountMicros" in fields:
            lines.append(_from_to("Daily budget", _micros(old("campaignBudget_amountMicros")), _micros(new("campaignBudget_amountMicros")), money))
        elif kind == "AD_GROUP" and op == "CREATE":
            add_group("Ad groups created", group)
        elif kind == "AD_GROUP":
            for f in fields:
                if f == "status" and not (new_group and new("adGroup_status") == "ENABLED"):
                    add_group(f"Ad groups {_VERB.get(new('adGroup_status'), 'changed status')}", group)
                elif f == "name" and not new_group:
                    add_group("Ad groups renamed", f"{old('adGroup_name')} → {new('adGroup_name') or group}" if old("adGroup_name") else group)
            rest = [f for f in fields if f not in ("status", "name")]
            if rest:
                add_group(f"Ad group bids or settings changed ({_setting_names(rest)})", group)
        elif kind == "AD_GROUP_AD" and op == "UPDATE" and "status" in fields:
            add_group(f"Ads {_VERB.get(new('adGroupAd_status'), 'changed status')} in", group)
        # skipped: ads, budgets and targeting created with a campaign or ad group; audience and bid-modifier changes
    for kind, names in groups.items():
        lines.append(f"{kind}: {', '.join(names)}" if names else kind)
    return lines


def google_ads_changes(hook_url, key, accounts, days, today):
    """{campaign: {day: [lines]}}, the first day covered, and notes. Changes older than CHANGE_DAYS are not kept by Google."""
    first = max(dt.date.fromisoformat(days[0]), today - dt.timedelta(days=CHANGE_DAYS - 1)).isoformat()
    notes = []
    if first > days[-1]:
        return {}, None, [f"Google Ads change history covers only the last {CHANGE_DAYS} days, so this report has none"]
    if first > days[0]:
        notes.append(f"Google Ads changes are shown from {first}: Google keeps {CHANGE_DAYS} days")
    events = collections.defaultdict(list)
    for account in accounts:
        try:
            rows = make_hook(hook_url, key, account, first, days[-1], "Google Ads change-log hook")
        except HookError as e:
            notes.append(f"{e} The report has no Google Ads changes for this account.")
            continue
        for r in rows:
            if not r.get("changeEvent_resourceName"):          # Make's placeholder row when nothing changed
                continue
            campaign = r.get("campaign_name") or r.get("changeEvent_newResource_campaign_name")
            when = (r.get("changeEvent_changeDateTime") or "")[:10]
            if campaign and first <= when <= days[-1]:
                events[(campaign, when)].append(r)
    changes = collections.defaultdict(dict)
    for (campaign, when), evs in sorted(events.items()):
        lines = change_lines(evs)
        if lines:
            changes[campaign][when] = lines
    return dict(changes), first, notes


_GADS_RANK = {"ENABLED": 0, "PAUSED": 1, "REMOVED": 2}


def google_ads_status(campaign_status, hub_key, groups):
    """Status of one Creative Hub creative in one Google Ads campaign.

    groups maps the Hub key of every ad group in the campaign to its status.
    The ad group's own state wins over the campaign's.
    """
    if hub_key is None:
        return "N/A"                       # not a Creative Hub creative
    if campaign_status is None or hub_key not in groups:
        return "Not found"                 # not in the accounts that were fetched
    if groups[hub_key] == "REMOVED":
        return "Removed"
    if campaign_status == "REMOVED":
        return "Campaign removed"
    if groups[hub_key] == "PAUSED":
        return "Paused"
    if campaign_status == "PAUSED":
        return "Campaign paused"
    return "Live"


def add_google_ads_status(rows, block):
    """Set `status` on every row of the Google Ads block from the hook's ad group rows."""
    campaigns = {}
    for r in rows:
        campaign = campaigns.setdefault(r.get("campaign_name"), {"status": r.get("campaign_status"), "groups": {}})
        if _GADS_RANK.get(r.get("campaign_status"), 9) < _GADS_RANK.get(campaign["status"], 9):
            campaign["status"] = r.get("campaign_status")
        key = creative_key(r.get("adGroup_name", ""))
        if key and _GADS_RANK.get(r.get("adGroup_status"), 9) < _GADS_RANK.get(campaign["groups"].get(key), 9):
            campaign["groups"][key] = r.get("adGroup_status")
    for row in block["rows"]:
        campaign = campaigns.get(row["campaign"])
        hub_key = creative_key(row["unit"]) if row.get("aliases") else None
        row["status"] = google_ads_status(campaign["status"] if campaign else None, hub_key, campaign["groups"] if campaign else {})
    return collections.Counter(row["status"] for row in block["rows"])


# ---- credentials from UATools -------------------------------------------------------------
# UATools holds the credentials. One shared access token unlocks them; it reaches this computer
# once, through an approval link, and is the only thing saved here. Credential values are
# fetched on every run and kept in memory only.

def state_dirs():
    return [Path.cwd() / ".marketing-analysis", Path.home() / ".config" / "marketing-analysis"]


def write_private(directory, name, text):
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return True
    except OSError:
        return False


def read_first(name):
    for directory in state_dirs():
        try:
            text = (directory / name).read_text().strip()
            if text:
                return text
        except OSError:
            pass
    return None


def remove_everywhere(name):
    for directory in state_dirs():
        try:
            (directory / name).unlink()
        except OSError:
            pass


def uatools(api, method, path, body=None, token=None):
    """One UATools call. Returns (status, json). Sends no Origin header, as UATools requires."""
    # a named User-Agent: Cloudflare in front of UATools rejects Python's default one (error 1010)
    headers = {"Accept": "application/json", "User-Agent": "marketing-analysis-plugin"}
    data = None
    if method == "POST":
        headers.update({"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        data = json.dumps(body).encode()
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(api.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except urllib.error.URLError as e:
        die(f"could not reach UATools at {api}: {e.reason}")


def code_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def collect_token(api, pending, seconds):
    """Poll for an approved request. Returns the token, 'pending', or 'gone'."""
    deadline = time.time() + seconds
    while True:
        status, payload = uatools(api, "POST", "/api/plugin/auth/token", {"code": pending["code"], "codeVerifier": pending["verifier"]})
        if status == 200 and payload.get("accessToken"):
            return payload["accessToken"]
        if status == 503:
            die("UATools has no plugin access token configured. Ask the UATools owner to set it.")
        if status != 202:
            return "gone"
        if time.time() + pending["interval"] > min(deadline, pending["expires"]):
            return "pending"
        time.sleep(pending["interval"])


def approval_message(pending, again):
    lines = ["Still waiting for approval." if again else "This computer is not approved for reports yet.",
             f"  1. Open {pending['url']}",
             "  2. Sign in with Google if asked, check the page shows code " + pending["code"] + ", and approve.",
             "  3. Run the same command again."]
    return "\n".join(lines)


def obtain_access_token(api):
    """Run the approval flow. Returns a token, or exits with APPROVAL_NEEDED after printing the link."""
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    pending = None
    saved = read_first("pending.json")
    if saved:
        try:
            pending = json.loads(saved)
        except ValueError:
            pending = None
        if not pending or pending.get("api") != api or time.time() >= pending.get("expires", 0):
            pending = None
            remove_everywhere("pending.json")
    if pending:
        result = collect_token(api, pending, 30)
        if result == "pending":
            print(approval_message(pending, again=True))
            sys.exit(APPROVAL_NEEDED)
        remove_everywhere("pending.json")
        if result != "gone":
            return result

    verifier = secrets.token_urlsafe(48)
    status, payload = uatools(api, "POST", "/api/plugin/auth/requests", {"codeChallenge": code_challenge(verifier)})
    if status == 503:
        die("UATools cannot issue approvals right now (no plugin access token configured, or too many open requests).")
    if status != 201:
        die(f"UATools refused to start an approval (HTTP {status}).")
    pending = {"api": api, "code": payload["code"], "url": payload["verificationUrl"], "verifier": verifier,
               "interval": max(1, int(payload.get("interval", 3))), "expires": time.time() + int(payload.get("expiresIn", 600))}
    if interactive:   # a person at a terminal: wait here, nothing about the request is written to disk
        print(approval_message(pending, again=False).rsplit("\n", 1)[0])
        print("  Waiting for approval...")
        try:
            import webbrowser
            webbrowser.open(pending["url"])
        except Exception:
            pass
        result = collect_token(api, pending, pending["expires"] - time.time())
        if result in ("pending", "gone"):
            die("the approval link expired before it was approved. Run the command again.")
        return result
    # run by an agent: it cannot show the link until this command returns, so keep the
    # request (owner-only file, at most ten minutes) and finish on the next run
    if not any(write_private(d, "pending.json", json.dumps(pending)) for d in reversed(state_dirs())):
        die("could not save the approval request on this computer.")
    print(approval_message(pending, again=False))
    sys.exit(APPROVAL_NEEDED)


def fetch_credentials(api):
    """Credentials from UATools as a dict, running the approval flow when this computer has no valid token."""
    token = os.environ.get("UATOOLS_ACCESS_TOKEN") or read_first("access-token")
    for attempt in range(2):
        if not token:
            token = obtain_access_token(api)
            saved = [write_private(d, "access-token", token) for d in state_dirs()]
            if not any(saved):
                print("  note: could not save the approval on this computer; it will be asked for again next time")
        status, payload = uatools(api, "GET", "/api/credentials/marketing-analysis", token=token)
        if status == 200:
            # values are typed by hand in the dashboard: tolerate stray spaces and wrapping quotes
            return {k: v.strip().strip('"').strip("'") for k, v in payload.items() if isinstance(v, str)}
        if status == 503:
            die("UATools has no plugin access token configured. Ask the UATools owner to set it.")
        if status == 401 and attempt == 0:   # the shared token was replaced: forget ours and ask again
            remove_everywhere("access-token")
            token = None
            continue
        die(f"UATools refused the credentials request (HTTP {status}).")


def count(row, field):
    return int(float(row.get(METRICS[field]) or 0))


def spend(row):
    return float(row.get("cost") or 0)


def remaining(c):
    return max(0, c["trials"] - c["converted"] - c["cancelled"] - c["billing"])


class Adjust:
    def __init__(self, token, base_url, app_token, date_from, date_to):
        self.token, self.base_url = token, base_url
        self.fixed = {
            "app_token__in": app_token,
            "date_period": f"{date_from}:{date_to}",
            "utc_offset": "+00:00",
            "ad_spend_mode": "network",
            "attribution_source": "first",
            "reattributed": "all",
            "cohort_maturity": "immature",
            "metrics": ",".join(["cost"] + list(METRICS.values())),
        }

    def rows(self, dimensions, **filters):
        params = dict(self.fixed, dimensions=dimensions, **filters)
        request = urllib.request.Request(
            self.base_url + "?" + urllib.parse.urlencode(params),
            headers={"Authorization": "Bearer " + self.token},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response).get("rows", [])
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace").replace(self.token, "***")
            die(f"Adjust returned HTTP {e.code} for dimensions={dimensions}: {body}")
        except urllib.error.URLError as e:
            die(f"could not reach Adjust: {e.reason}")


def allocate(organic_count, eligible, weights):
    """Split a whole count among eligible networks by weight: round down, leftover to the heaviest."""
    shares = {n: 0 for n in eligible}
    if not eligible or organic_count <= 0:
        return shares
    total_weight = sum(weights[n] for n in eligible)
    for n in eligible:
        shares[n] = organic_count * weights[n] // total_weight
    shares[max(eligible, key=lambda n: weights[n])] += organic_count - sum(shares.values())
    return shares


def build(adjust, app, networks_cfg, days):
    weights = {n: c["organicWeight"] for n, c in networks_cfg.items()}
    warnings = []

    # ---- networks and whole-app days, with Organic allocated per day ----
    by = collections.defaultdict(lambda: {"cost": 0.0, **{f: 0 for f in COUNTS}})
    for r in adjust.rows("day,channel"):
        cell = by[(r["day"], r["channel"])]
        cell["cost"] += spend(r)
        for f in COUNTS:
            cell[f] += count(r, f)
    channels = sorted({ch for (_, ch) in by if ch != ORGANIC})
    net = {ch: {"spend": 0.0, "remaining": 0, **{f: [0, 0] for f in COUNTS}} for ch in channels}
    daily = []
    for day in days:
        eligible = [ch for ch in channels if ch in weights and by[(day, ch)]["cost"] > 0]
        organic = by[(day, ORGANIC)]
        modeled = {ch: {} for ch in channels}
        for f in COUNTS:
            shares = allocate(organic[f], eligible, weights)
            for ch in channels:
                extra = shares.get(ch, 0)
                modeled[ch][f] = by[(day, ch)][f] + extra
                net[ch][f][0] += modeled[ch][f]
                net[ch][f][1] += extra
        day_total = {"day": day, "spend": 0.0, **{f: 0 for f in COUNTS if f != "installs"}}
        for ch in channels:
            net[ch]["spend"] += by[(day, ch)]["cost"]
            net[ch]["remaining"] += remaining(modeled[ch])
            day_total["spend"] += by[(day, ch)]["cost"]
            for f in COUNTS:
                if f != "installs":
                    day_total[f] += modeled[ch][f]
        if not eligible:  # keep unallocated Organic in the app total
            for f in COUNTS:
                if f != "installs":
                    day_total[f] += organic[f]
        day_total["spend"] = round(day_total["spend"], 2)
        daily.append(day_total)

    listed = sorted((ch for ch in channels if net[ch]["spend"] > 0), key=lambda ch: -net[ch]["spend"])
    networks, creatives = [], []
    for ch in listed:
        entry = {"name": ch, "spend": round(net[ch]["spend"], 2)}
        for f in COUNTS:
            entry[f] = {"v": net[ch][f][0], "org": net[ch][f][1]}
        entry["remaining"] = net[ch]["remaining"]
        entry["campaigns"] = grouped(adjust.rows("day,campaign_network", channel__in=ch), ["campaign_network"], days, "name")
        networks.append(entry)

        cfg = networks_cfg.get(ch)
        if not cfg:
            warnings.append(f"{ch}: no creative dimensions configured, creatives skipped")
            continue
        dims = cfg["creativeDimensions"].split(",")
        rows = grouped(adjust.rows("day," + ",".join(dims), channel__in=ch), dims, days, "unit", with_daily=True)
        creatives.append({"network": ch, "unitLabel": cfg["unitLabel"], "rows": rows})

    return {"networks": networks, "creatives": creatives, "daily": daily}, warnings


def grouped(rows, dims, days, label_key, with_daily=False):
    """Sum daily rows per dimension combination; remaining is computed per day, then summed."""
    index = {d: i for i, d in enumerate(days)}
    out = collections.OrderedDict()
    for r in rows:
        key = tuple(r.get(d) or "" for d in dims)
        item = out.get(key)
        if item is None:
            item = out[key] = {"key": key, "spend": 0.0, **{f: 0 for f in COUNTS}, "remaining": 0, "dailySpend": [0.0] * len(days)}
        counts = {f: count(r, f) for f in COUNTS}
        item["spend"] += spend(r)
        for f in COUNTS:
            item[f] += counts[f]
        item["remaining"] += remaining(counts)
        if r.get("day") in index:
            item["dailySpend"][index[r["day"]]] += spend(r)
    result = []
    for item in sorted(out.values(), key=lambda x: -x["spend"]):
        if item["spend"] <= 0:  # rules: list every row with spend above $0
            continue
        key = item.pop("key")
        daily_spend = [round(v, 2) for v in item.pop("dailySpend")]
        row = {}
        if label_key == "unit":
            row["campaign"] = key[0]
            row["unit"] = " · ".join(key[1:])
        else:
            row["name"] = key[0]
        row["spend"] = round(item["spend"], 2)
        row.update({f: item[f] for f in COUNTS})
        row["remaining"] = item["remaining"]
        if with_daily:
            row["dailySpend"] = daily_spend
        result.append(row)
    return result


def dump(data):
    """JSON with one row per line, so the data block stays readable and diffable."""
    j = lambda x: json.dumps(x, ensure_ascii=False)
    parts = []
    for key, value in data.items():
        if key == "networks":
            nets = []
            for n in value:
                head = {k: v for k, v in n.items() if k != "campaigns"}
                camps = ",\n".join("      " + j(c) for c in n["campaigns"])
                nets.append("    " + j(head)[:-1] + ', "campaigns": [\n' + camps + "\n    ]}")
            parts.append('  "networks": [\n' + ",\n".join(nets) + "\n  ]")
        elif key == "creatives":
            blocks = []
            for b in value:
                rows = ",\n".join("      " + j(r) for r in b["rows"])
                extra = ""
                if "changes" in b:
                    camps = ",\n".join("        %s: %s" % (j(c), j(d)) for c, d in b["changes"].items())
                    extra = ', "changesFrom": %s, "changes": {\n%s\n    }' % (j(b["changesFrom"]), camps)
                blocks.append('    { "network": %s, "unitLabel": %s%s, "rows": [\n%s\n    ]}' % (j(b["network"]), j(b["unitLabel"]), extra, rows))
            parts.append('  "creatives": [\n' + ",\n".join(blocks) + "\n  ]")
        elif key == "daily":
            parts.append('  "daily": [\n' + ",\n".join("    " + j(d) for d in value) + "\n  ]")
        else:
            parts.append("  %s: %s" % (j(key), j(value)))
    text = "{\n" + ",\n".join(parts) + "\n}"
    assert json.loads(text) == data
    return text


def main():
    config = json.loads(CONFIG.read_text())
    config.setdefault("defaultDays", 7)
    # --config has to be known before the app list is final, so look for it first
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config")
    config_path = pre.parse_known_args()[0].config
    notes = []
    override_path = Path(config_path or OVERRIDE_FILE)
    if override_path.is_file():
        try:
            override = json.loads(override_path.read_text())
        except json.JSONDecodeError as e:
            die(f"{override_path} is not valid JSON: {e}")
        notes = apply_overrides(config, override, override_path.name)
    elif config_path:
        die(f"{config_path} not found")
    names = ", ".join(a["name"] for a in config["apps"])
    p = argparse.ArgumentParser(description="Build the HTML performance report for one app from Adjust.")
    p.add_argument("--app", required=True, help=f"app name or Adjust app token ({names})")
    p.add_argument("--from", dest="date_from", help="first cohort day, YYYY-MM-DD (UTC)")
    p.add_argument("--to", dest="date_to", help="last cohort day, YYYY-MM-DD (UTC)")
    p.add_argument("--days", type=int, help=f"length of the default period when no dates are given (default {config['defaultDays']})")
    p.add_argument("--target-cpa", type=float, help="target CPA for this run only")
    p.add_argument("--config", help=f"personal settings file (default: {OVERRIDE_FILE} in the current folder, if present)")
    p.add_argument("--google-ads-accounts", help=f"comma-separated Google Ads accounts to check for creative status, instead of the "
                   f"app's own in the config (known: {','.join(config['googleAdsAccounts'])})")
    p.add_argument("--out", help="output file (default: reports/<app>-<from>_<to>.html in the current folder)")
    p.add_argument("--env-file", default=".env", help="development only: file with credentials that take priority over UATools")
    args = p.parse_args()

    app, unclear = resolve_app(config["apps"], args.app)
    if unclear:
        die(f"'{args.app}' could be {' or '.join(unclear)}. Ask which one is meant, then run again with that name.")
    if not app:
        die(f"unknown app '{args.app}'. Known apps: {names}")
    if args.target_cpa is not None:
        if args.target_cpa <= 0:
            die("--target-cpa must be above 0")
        if args.target_cpa != app["targetCpa"]:
            notes.append(f"{app['name']}: targetCpa {app['targetCpa']} -> {args.target_cpa:g} (--target-cpa)")
        app = dict(app, targetCpa=int(args.target_cpa) if args.target_cpa.is_integer() else args.target_cpa)
    if app.get("targetCpa") is None:
        die(f"{app['name']} has no targetCpa in config.json yet. Set it there, or pass --target-cpa for this run.")
    default_days = args.days if args.days is not None else config["defaultDays"]
    if not 1 <= default_days <= 90:
        die("--days must be from 1 to 90")

    today = dt.datetime.now(dt.timezone.utc).date()
    if bool(args.date_from) != bool(args.date_to):
        die("give both --from and --to, or neither for the latest complete UTC days")
    try:
        date_to = dt.date.fromisoformat(args.date_to) if args.date_to else today - dt.timedelta(days=1)
        date_from = dt.date.fromisoformat(args.date_from) if args.date_from else today - dt.timedelta(days=default_days)
    except ValueError:
        die("dates must be YYYY-MM-DD")
    if date_from > date_to:
        die("--from is after --to")
    days = [(date_from + dt.timedelta(days=i)).isoformat() for i in range((date_to - date_from).days + 1)]

    load_env_file(Path(args.env_file))
    # the environment and .env win (development); anything still missing comes from UATools
    if any(not os.environ.get(name) for name in REQUIRED_CREDENTIALS + MINTEGRAL_CREDENTIALS + GOOGLE_ADS_CREDENTIALS + (GOOGLE_ADS_CHANGELOG,)):
        api = os.environ.get("UATOOLS_API_URL") or config["urls"].get("uatools")
        if api:
            for name, value in fetch_credentials(api).items():
                if not os.environ.get(name):
                    os.environ[name] = value
    missing = [name for name in REQUIRED_CREDENTIALS if not os.environ.get(name)]
    if missing:
        die(f"{', '.join(missing)} missing. Add {'it' if len(missing) == 1 else 'them'} in UATools under Debug > Plugin Credentials "
            f"(or, for development, in the environment or {args.env_file}).")
    token = os.environ["ADJUST_API_TOKEN"]
    hub_url, hub_key = os.environ["CREATIVE_HUB_SUPABASE_URL"], os.environ["CREATIVE_HUB_SUPABASE_SERVICE_ROLE_KEY"]
    adjust = Adjust(token, config["urls"]["adjust"], app["adjustToken"], days[0], days[-1])

    body, warnings = build(adjust, app, config["networks"], days)
    try:
        body["creatives"], hub_stats = merge_by_hub(CreativeHub(hub_url, hub_key), app["adjustToken"], body["creatives"])
    except urllib.error.HTTPError as e:
        die(f"Creative Hub returned HTTP {e.code}. Check CREATIVE_HUB_SUPABASE_URL and CREATIVE_HUB_SUPABASE_SERVICE_ROLE_KEY.")
    except urllib.error.URLError as e:
        die(f"could not reach Creative Hub: {e.reason}")
    mintegral_counts = None
    mintegral_block = next((b for b in body["creatives"] if b["network"] == MINTEGRAL and b["rows"]), None)
    if mintegral_block:
        missing = [name for name in MINTEGRAL_CREDENTIALS if not os.environ.get(name)]
        if missing:
            die(f"{', '.join(missing)} missing; this report has Mintegral spend. Add them in UATools under Debug > Plugin Credentials "
                f"(or, for development, in the environment or {args.env_file}).")
        try:
            mintegral_counts = add_mintegral_status(
                MintegralApi(config["urls"]["mintegral"], os.environ["MINTEGRAL_ACCESS_KEY"], os.environ["MINTEGRAL_API_KEY"]), mintegral_block)
        except urllib.error.HTTPError as e:
            die(f"Mintegral returned HTTP {e.code}. Check MINTEGRAL_ACCESS_KEY and MINTEGRAL_API_KEY.")
        except urllib.error.URLError as e:
            die(f"could not reach Mintegral: {e.reason}")
    google_counts, change_count = None, None
    google_block = next((b for b in body["creatives"] if b["network"] == GOOGLE_ADS and b["rows"]), None)
    if google_block:
        missing = [name for name in GOOGLE_ADS_CREDENTIALS if not os.environ.get(name)]
        if missing:
            die(f"{', '.join(missing)} missing; this report has Google Ads spend. Add {'it' if len(missing) == 1 else 'them'} in UATools under "
                f"Debug > Plugin Credentials (or, for development, in the environment or {args.env_file}).")
        known = config["googleAdsAccounts"]
        accounts = ([a.strip() for a in args.google_ads_accounts.split(",") if a.strip()] if args.google_ads_accounts
                    else list(app.get("googleAdsAccounts") or []))          # the app's own accounts: no wasted hook runs
        lookup = {a.lower(): a for a in known}
        unknown = [a for a in accounts if str(a).lower() not in lookup]
        if unknown:
            die(f"unknown Google Ads account {', '.join(map(str, unknown))}. Known accounts: {', '.join(known)}")
        accounts = list(dict.fromkeys(lookup[a.lower()] for a in accounts))
        if not accounts:
            notes.append(f"{app['name']}: no Google Ads accounts in the config, so Google Ads status was not checked")
        hook_rows = []
        for account in accounts:                                            # one request per account
            hook_rows += google_ads_rows(os.environ["GOOGLE_ADS_HOOK_URL"], os.environ["GOOGLE_ADS_HOOK_KEY"], account, days[0], days[-1])
        google_counts = add_google_ads_status(hook_rows, google_block)
        if accounts and os.environ.get(GOOGLE_ADS_CHANGELOG):
            changes, changes_from, change_notes = google_ads_changes(
                os.environ[GOOGLE_ADS_CHANGELOG], os.environ["GOOGLE_ADS_HOOK_KEY"], accounts, days, today)
            notes += change_notes
            if changes_from:
                google_block["changesFrom"] = changes_from
                google_block["changes"] = {c: d for c, d in changes.items() if c in {r["campaign"] for r in google_block["rows"]}}
                change_count = sum(len(lines) for d in google_block["changes"].values() for lines in d.values())
        elif accounts:
            notes.append(f"{GOOGLE_ADS_CHANGELOG} missing, so the report has no Google Ads changes. Add it in UATools under Debug > Plugin Credentials")
    data = {
        "app": app["name"],
        "targetCpa": app["targetCpa"],
        "trialDays": app.get("trialDays"),
        "period": {"from": days[0], "to": days[-1]},
        # the w0 window of the last cohort day is complete only 7 days after it
        "immature": today < date_to + dt.timedelta(days=7),
        **body,
    }

    template = TEMPLATE.read_text()
    marker = re.compile(r'(<script id="report-data" type="application/json">\n).*?(\n</script>)', re.S)
    if not marker.search(template):
        die("report-data block not found in the template")
    html = marker.sub(lambda m: m.group(1) + dump(data) + m.group(2), template, count=1)

    slug = re.sub(r"[^a-z0-9]+", "-", app["name"].lower()).strip("-")
    out = Path(args.out) if args.out else Path("reports") / f"{slug}-{days[0]}_{days[-1]}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)

    total_spend = sum(d["spend"] for d in data["daily"])
    converted = sum(d["converted"] for d in data["daily"])
    left = sum(remaining(d) for d in data["daily"])
    print(f"{app['name']} {days[0]} to {days[-1]}" + (" (immature)" if data["immature"] else ""))
    print(f"  spend ${total_spend:,.2f} | trials {sum(d['trials'] for d in data['daily'])} | converted {converted} | remaining {left}")
    if converted:
        print(f"  CPA so far ${total_spend / converted:,.2f} vs target ${app['targetCpa']}")
    for n in data["networks"]:
        creative_rows = next((len(b["rows"]) for b in data["creatives"] if b["network"] == n["name"]), 0)
        print(f"  {n['name']}: ${n['spend']:,.2f}, {len(n['campaigns'])} campaigns, {creative_rows} creative rows")
    after = sum(len(b["rows"]) for b in data["creatives"])
    print(f"  Creative Hub ({hub_stats['hubApp']}): {hub_stats['mapped']} of {hub_stats['rows']} rows mapped to {len(hub_stats['creatives'])} creatives; "
          f"{hub_stats['rows']} rows became {after}; {hub_stats['unmatchedRows']} rows not in Hub (${hub_stats['unmatchedSpend']:,.2f})")
    if hub_stats["archived"]:
        print(f"  archived in Creative Hub but spending: {len(hub_stats['archived'])} creatives, ${sum(hub_stats['archived'].values()):,.2f}")
    if mintegral_counts:
        print("  Mintegral status: " + ", ".join(f"{n} {s}" for s, n in mintegral_counts.most_common()))
    if google_counts:
        print(f"  Google Ads status ({', '.join(accounts) or 'no accounts'}): " + ", ".join(f"{n} {s}" for s, n in google_counts.most_common()))
    if change_count is not None:
        print(f"  Google Ads changes from {google_block['changesFrom']}: {change_count} lines in {len(google_block['changes'])} campaigns")
    for note in notes:
        print("  note: " + note)
    for w in warnings:
        print("  warning: " + w)
    print(f"  wrote {out}")


if __name__ == "__main__":
    main()
