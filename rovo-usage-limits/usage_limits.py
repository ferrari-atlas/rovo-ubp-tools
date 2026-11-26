#!/usr/bin/env python3
"""
Set, change and remove monthly Rovo credit limits for people in an organisation.

Atlassian only stores limits per person. This tool turns "everyone", "this group" or
"these people" into the right list of people and limits, shows you what would change,
and then either:
  - gives you a file to upload in Atlassian Administration
    (Usage > Meters > Rovo credits > Set usage limits), or
  - makes the changes for you through the API.

Commands (run "python3 usage_limits.py COMMAND --help" for details):
  check-setup      Test the connection and show what the organisation looks like. Changes nothing.
  show-limits      Show current limits and usage for chosen people. Changes nothing.
  ui-set-limits    Work out the changes and write a file to upload in Atlassian Administration.
                   Sends nothing to Atlassian.
  api-set-limits   Work out the changes, show them, ask, then set the limits straight away.
                   Add --dry-run to only look.
  fill-in-missing  Give a limit to people who do not have one yet (for example new joiners).
                   Changes nobody who already has a limit, so it can be scheduled.
  forget-keys      Remove the saved organisation ID and API key from the Keychain.

Saying who gets which limit (for ui-set-limits, api-set-limits and fill-in-missing):
  - For one change: --everyone, --group NAME or --person EMAIL-OR-ID, together with --limit.
  - For several different limits at once: --file set-limits.csv
    (start from templates/set-limits.csv).

Typical use:
  1. python3 usage_limits.py check-setup --org acme
  2. python3 usage_limits.py api-set-limits --org acme --file set-limits.csv --dry-run
  3. Run it again without --dry-run to set the limits, or use ui-set-limits to get a file to upload.

Requires Python 3.9+. No other packages.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import rovo_common as rc
from rovo_common import ApiError, Client

KEYCHAIN_SERVICE = "rovo-usage-limits"
MIN_LIMIT = 25                 # smallest limit the service accepts
UNLIMITED = "unlimited"       # a rule's limit meaning 'as much as the organisation allowance'
MAX_LIMIT = 2**63 - 1          # largest limit the service accepts (a 64-bit whole number; found by testing)
READ_GROUP = 100               # people per "read limits" request
WRITE_GROUP = 50               # people per "set limits" request
CONFIRM_ABOVE = 500            # more changes than this need a typed confirmation
MAX_FILE_BYTES = 9 * 1024 * 1024   # the upload page allows 10 MiB; stay clear of it
MAX_FILE_AGE_HOURS = 24
DEFAULT_RPS = 3.0
UPLOAD_HEADER = ["accountId", "limit"]
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{8,}$")
EXCEL_DAMAGE_RE = re.compile(r"^\d+(\.\d+)?[eE]\+\d+$")   # an ID that Excel turned into 5.01E+23 (real IDs never contain '+')

# Column names in the admin "export users" file. These are best guesses, so the first
# run prints which columns it found.
ID_COLUMNS = ("user id", "userid", "account id", "accountid", "id")
EMAIL_COLUMNS = ("email", "user email", "email address")
NAME_COLUMNS = ("name", "user name", "display name", "full name")
STATUS_COLUMNS = ("status", "user status", "account status")
GROUP_COLUMNS = ("groups", "group", "user groups", "group names")

ask = input   # replaced in tests


def die(message):
    sys.exit(message)


def chunked(items, size):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def now_utc():
    return datetime.now(timezone.utc)


# ----------------------------------------------------------------- saved settings

def get_org_settings(org_name):
    """Returns (org_id, api_key). Environment variables win, then the Keychain, then a prompt."""
    org_id = os.environ.get("ROVO_ORG_ID")
    api_key = os.environ.get("ROVO_ORG_API_KEY")
    if org_id and api_key:
        return org_id.strip(), api_key.strip()
    org_id = rc.kc_get(KEYCHAIN_SERVICE, f"{org_name}:org_id")
    api_key = rc.kc_get(KEYCHAIN_SERVICE, f"{org_name}:api_key")
    if org_id and api_key:
        return org_id, api_key
    print(f"No saved settings for '{org_name}'. Enter them now.")
    print("  Organisation ID: the part after /o/ in the Atlassian Administration address.")
    print("  API key: Atlassian Administration > Organization settings > API keys > "
          "Create API key > API key without scopes.")
    print("  (A personal API token will not work. Keys expire after 7 days unless you pick a later date.)\n")
    org_id = input("Organisation ID: ").strip()
    api_key = rc.prompt_secret("API key (paste it; nothing will show)")
    if not org_id or not api_key:
        die("The organisation ID and the API key are both needed.")
    if len(api_key) == 128:
        print("Warning: the key is exactly 128 characters long, which is how long a cut-off key would be. "
              "If the key is rejected, paste it again.")
    if rc.IS_MAC:
        rc.kc_save_value(KEYCHAIN_SERVICE, f"{org_name}:org_id", org_id)
        rc.kc_save_secret(KEYCHAIN_SERVICE, f"{org_name}:api_key", api_key)
        print("Saved to your login Keychain.\n")
    else:
        print("(Not saved on this computer. You will be asked again next time.)\n")
    return org_id, api_key


def forget_keys(org_name):
    rc.kc_delete(KEYCHAIN_SERVICE, f"{org_name}:org_id")
    rc.kc_delete(KEYCHAIN_SERVICE, f"{org_name}:api_key")
    print(f"Removed the saved settings for '{org_name}' (if there were any).")


# ----------------------------------------------------------------- credits meter

def explain_api_error(e):
    if e.status == 401:
        return ("The API key was not accepted. It is probably wrong or has expired. Create a new key "
                "(Atlassian Administration > Organization settings > API keys), then run "
                "'forget-keys' and try again.")
    if e.status == 403:
        return "The API key does not have access to this organisation ID. Check both belong to the same organisation."
    return f"The request failed: {e.detail()}"


def find_meter(client, org_id):
    try:
        _, body = client.request("GET", f"/v1/orgs/{org_id}/meters?key=rovo-credits")
    except ApiError as e:
        if e.status == 404 and "match any route" in (e.body or ""):
            die("The credits meter service did not recognise this request for this organisation (HTTP 404, "
                "'Request failed to match any route'). The key and organisation ID work, so the Meters API is most "
                "likely not switched on for this organisation yet. Ask the Atlassian "
                "account manager to enable it.")
        raise
    data = body.get("data") or []
    if not data:
        die("The Rovo credits meter was not found for this organisation. It may not be switched on yet; "
            "contact Atlassian support.")
    meter = data[0]
    if not (meter.get("limits") or {}).get("supported"):
        die("This organisation's Rovo credits meter does not support limits, so nothing can be set.")
    return meter


def read_states(client, org_id, meter_id, account_ids, say=None):
    """Current limit and usage for each person. Returns {accountId: record}."""
    ids = list(account_ids)
    states = {}
    for n, group in enumerate(chunked(ids, READ_GROUP), 1):
        _, body = client.request("POST", f"/v1/orgs/{org_id}/meters/{meter_id}/usage/search",
                                 {"filters": {"accountIds": group}})
        records = body.get("data") or []
        if len(records) != len(group):
            die(f"The service returned {len(records)} results for {len(group)} people. Stopping so nothing is guessed.")
        for sent_id, rec in zip(group, records):
            states[rec.get("accountId") or sent_id] = rec
        if say and len(ids) > READ_GROUP:
            say(f"  Read current limits: {min(n * READ_GROUP, len(ids))} of {len(ids)}")
    return states


def set_limits(client, org_id, meter_id, rows):
    """rows: [(accountId, int)]. Returns {accountId: None if saved, else a reason}."""
    _, body = client.request("PUT", f"/v1/orgs/{org_id}/meters/{meter_id}/limits",
                             {"rows": [{"accountId": a, "limit": n} for a, n in rows]}, ok=(200, 207))
    outcome = {a: "The service sent no result for this person." for a, _ in rows}
    results = body.get("data") or []
    for i, rec in enumerate(results):
        # The service returns one result per row, in request order. A result's accountId can be null,
        # so fall back to the row's position.
        account_id = rec.get("accountId") or (rows[i][0] if len(results) == len(rows) else None)
        if rec.get("status") == "SUCCESS":
            outcome[account_id] = None
        else:
            err = rec.get("error") or {}
            kind = str(err.get("type", "")).rstrip("/").split("/")[-1]
            outcome[account_id] = ": ".join(x for x in (kind, err.get("detail") or err.get("title")) if x) \
                or "The service refused this limit."
    return outcome


def remove_limit(client, org_id, meter_id, account_id):
    """Returns None when the limit is gone (including 'there was none'), else a reason."""
    try:
        client.request("DELETE", f"/v1/orgs/{org_id}/meters/{meter_id}/limits/{account_id}", ok=(200, 204))
        return None
    except ApiError as e:
        if e.status == 404 and "limit-not-found" in (e.body or ""):
            return None
        if e.status in (401, 403):
            raise
        return e.detail()


# ----------------------------------------------------------------- people list

class User:
    def __init__(self, account_id, email="", name="", active=True, groups=(), status=""):
        self.account_id, self.email, self.name = account_id, email, name
        self.active, self.groups = active, set(groups)
        self.status = status or ("active" if active else "")


class People:
    """The organisation's people, read from the admin 'export users' file."""

    def __init__(self, users):
        self.users = {u.account_id: u for u in users}
        self.from_file = False
        self.by_email = {}
        self.groups = {}        # lower-case name -> (display name, set of account IDs)
        for u in users:
            if u.email:
                self.by_email.setdefault(u.email.lower(), []).append(u.account_id)
            for g in u.groups:
                self.groups.setdefault(g.lower(), (g, set()))[1].add(u.account_id)

    @classmethod
    def from_export(cls, path, say=print):
        try:
            handle = open(path, newline="", encoding="utf-8-sig")
        except OSError as e:
            die(f"Cannot open the users file: {e}")
        with handle:
            reader = csv.DictReader(handle)
            headers = {(h or "").strip().lower(): h for h in (reader.fieldnames or [])}

            def pick(options):
                return next((headers[o] for o in options if o in headers), None)

            id_col, email_col = pick(ID_COLUMNS), pick(EMAIL_COLUMNS)
            name_col, status_col, group_col = pick(NAME_COLUMNS), pick(STATUS_COLUMNS), pick(GROUP_COLUMNS)
            if not id_col:
                die(f"The users file has no account ID column. Columns found: {', '.join(reader.fieldnames or [])}. "
                    f"Expected one named like 'User ID'.")
            users = []
            for row in reader:
                account_id = (row.get(id_col) or "").strip()
                if not account_id:
                    continue
                status = (row.get(status_col) or "").strip().lower() if status_col else ""
                groups = [g.strip() for g in re.split(r"[;,|]", row.get(group_col) or "") if g.strip()] if group_col else []
                users.append(User(account_id, (row.get(email_col) or "").strip() if email_col else "",
                                  (row.get(name_col) or "").strip() if name_col else "",
                                  status in ("", "active"), groups, status=status))
        say(f"Read {len(users)} people from the users file "
            f"(account ID: '{id_col}'; email: {email_col or 'not found'}; groups: {group_col or 'not found'}; "
            f"status: {status_col or 'not found, treating everyone as active'}).")
        people = cls(users)
        people.from_file = True
        return people


def _pages(client, path, body, key="data"):
    """Yields every item from a paged directory search (follows the 'next' cursor)."""
    body = dict(body, limit=100)
    while True:
        _, resp = client.request("POST", path, body)
        yield from resp.get(key) or []
        nxt = (resp.get("links") or {}).get("next")
        if not nxt:
            return
        body["cursor"] = nxt


def find_directory(client, org_id, wanted=None):
    _, resp = client.request("GET", f"/v2/orgs/{org_id}/directories")
    found = resp.get("data") or []
    if wanted:
        return wanted
    if len(found) == 1:
        return found[0]["directoryId"]
    names = ", ".join(f"{d.get('name')} ({d.get('directoryId')})" for d in found) or "none found"
    die(f"This organisation has {len(found)} directories: {names}. Choose one with --directory-id.")


def _user_from_api(item):
    return User(item["accountId"], item.get("email") or "", item.get("name") or "",
                item.get("status") == "active" and item.get("accountType") == "atlassian",
                status=item.get("status") or "")


def people_from_directory(client, org_id, directory_id, rules, say=print):
    """Looks up only what the rules need, straight from the directory (no export file)."""
    base = f"/v2/orgs/{org_id}/directories/{directory_id}"
    users, groups, problems = {}, {}, []
    if any(r.kind == "everyone" for r in rules):
        say("Reading everyone in the directory ...")
        for item in _pages(client, f"{base}/users/search", {"status": ["active"]}):
            users[item["accountId"]] = _user_from_api(item)
        say(f"  {len(users)} people found.")
    for rule in (r for r in rules if r.kind == "group"):
        matches = [g for g in _pages(client, f"{base}/groups/search", {"searchTerm": rule.key})
                   if rule.key.lower() in (g.get("name", "").lower(), g.get("id", "").lower())]
        if not matches:
            problems.append(f"No group called '{rule.key}'.")
            continue
        if len(matches) > 1:
            problems.append(f"More than one group is called '{rule.key}'. Use the group ID instead: "
                            + ", ".join(g["id"] for g in matches))
            continue
        group = matches[0]
        say(f"Reading the members of group '{group['name']}' ...")
        members = set()
        for item in _pages(client, f"{base}/users/search", {"groupIds": [group["id"]], "status": ["active"]}):
            users.setdefault(item["accountId"], _user_from_api(item))
            members.add(item["accountId"])
        say(f"  {len(members)} members found.")
        groups[rule.key.lower()] = (group["name"], members)
    emails = sorted({r.key.lower() for r in rules if r.kind == "person" and "@" in r.key})
    for i in range(0, len(emails), 100):
        for item in _pages(client, f"{base}/users/search", {"emails": emails[i:i + 100]}):
            users.setdefault(item["accountId"], _user_from_api(item))
    if problems:
        die("Some of what you asked for could not be worked out, so nothing was changed:\n" + "\n".join("  - " + p for p in problems))
    people = People(users.values())
    people.groups = groups
    return people


# ----------------------------------------------------------------- rules

class Rule:
    def __init__(self, kind, key, limit):
        self.kind, self.key, self.limit = kind, key, limit   # limit: whole number, UNLIMITED, or None = remove the limit

    def label(self):
        who = "everyone" if self.kind == "everyone" else f"{self.kind}:{self.key}"
        return f"{who} -> {'no limit' if self.limit is None else self.limit}"


def parse_limit_text(text):
    text = (text or "").strip().lower()
    if text in ("none", "delete", "remove"):
        return None
    if text == UNLIMITED:
        return UNLIMITED
    if not re.fullmatch(r"\d+", text):
        raise ValueError(f"'{text}' is not a whole number, 'none' or 'unlimited'")
    n = int(text)
    if n < MIN_LIMIT:
        raise ValueError(f"{n} is too small. The smallest limit is {MIN_LIMIT}")
    if n > MAX_LIMIT:
        raise ValueError(f"{n} is too large. The largest limit the service accepts is {MAX_LIMIT}")
    return n


def parse_who(text):
    text = text.strip()
    if text.lower() == "everyone":
        return "everyone", ""
    kind, sep, key = text.partition(":")
    kind, key = kind.strip().lower(), key.strip()
    if kind not in ("group", "person") and (ACCOUNT_ID_RE.match(text) or "@" in text):
        return "person", text          # a bare account ID or email, as in the admin upload file
    if kind not in ("group", "person") or not key:
        raise ValueError(f"'{text}' should be 'everyone', 'group:NAME' or 'person:EMAIL-OR-ACCOUNT-ID'")
    return kind, key


def load_rules_file(path):
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as e:
        die(f"Cannot open the set-limits file: {e}")
    rules, problems = [], []
    with handle:
        lines = [line for line in handle if line.strip() and not line.lstrip().startswith("#")]
        reader = csv.DictReader(lines)
        if [h.strip().lower() for h in (reader.fieldnames or [])] not in (["who", "limit"], ["accountid", "limit"]):
            die("The set-limits file needs the header row: who,limit  (a file in the admin upload format, "
                "accountId,limit, also works)")
        for n, row in enumerate(reader, 2):
            row = {k.strip().lower(): v for k, v in row.items() if k}
            row["who"] = row.get("who") or row.get("accountid")
            try:
                kind, key = parse_who(row.get("who") or "")
                rules.append(Rule(kind, key, parse_limit_text(row.get("limit"))))
            except ValueError as e:
                problems.append(f"  line {n}: {e}")
    if problems:
        die("The set-limits file has problems:\n" + "\n".join(problems))
    if not rules:
        die("The set-limits file has no lines in it.")
    return rules


def rules_from_options(args):
    """One-off changes from the command line. Every selected person/group gets the same --limit."""
    selectors = ([("everyone", "")] if args.everyone else []) + \
                [("group", g) for g in args.group] + [("person", p) for p in args.person]
    if not selectors:
        return []
    if args.limit is None:
        die("Say what limit to set with --limit (a whole number of 25 or more, 'unlimited' (the organisation's allowance), or 'none' to remove limits).")
    try:
        limit = parse_limit_text(args.limit)
    except ValueError as e:
        die(f"--limit: {e}")
    return [Rule(kind, key, limit) for kind, key in selectors]


def check_account_id(value):
    if EXCEL_DAMAGE_RE.match(value):
        return "looks like Excel changed it into a number (for example 5.01E+23). Get the ID again from the admin site"
    if not ACCOUNT_ID_RE.match(value):
        return "does not look like an Atlassian account ID"
    return None


def resolve_targets(rules, people):
    """Turn rules into {accountId: (limit or None, rule label, used_everyone)}.

    A person rule beats a group rule, which beats 'everyone'. Between rules of the same
    kind the highest limit wins: 'unlimited' is the highest and 'none' (remove the limit) the lowest.
    """
    tier = {"everyone": 1, "group": 2, "person": 3}
    problems, best = [], {}

    def offer(account_id, rule):
        rank = (tier[rule.kind], math.inf if rule.limit == UNLIMITED else -1 if rule.limit is None else rule.limit)
        if account_id not in best or rank > best[account_id][0]:
            best[account_id] = (rank, rule)

    for rule in rules:
        if rule.kind == "everyone":
            if people is None:
                problems.append("'everyone' needs the users file. Add --users-export FILE.")
                continue
            for u in people.users.values():
                if u.active:
                    offer(u.account_id, rule)
        elif rule.kind == "group":
            if people is None:
                problems.append(f"group:{rule.key} needs the users file. Add --users-export FILE.")
                continue
            found = people.groups.get(rule.key.lower())
            if not found:
                known = sorted(g for g, _ in people.groups.values())
                problems.append(f"No group called '{rule.key}' in the users file. Groups found: "
                                f"{', '.join(known[:15]) or 'none'}{' ...' if len(known) > 15 else ''}")
                continue
            for account_id in found[1]:
                if people.users[account_id].active:
                    offer(account_id, rule)
        else:
            if "@" in rule.key:
                if people is None:
                    problems.append(f"person:{rule.key} is an email, which needs the users file. Add --users-export FILE.")
                    continue
                matches = people.by_email.get(rule.key.lower(), [])
                if not matches:
                    problems.append(f"No one with the email '{rule.key}' was found in the directory"
                                    f"{' (or in the users file)' if people.from_file else ''}. "
                                    f"They may have been removed or not accepted their invitation yet.")
                    continue
                if len(matches) > 1:
                    problems.append(f"More than one account has the email '{rule.key}'. Use the account ID instead.")
                    continue
                offer(matches[0], rule)
            else:
                why = check_account_id(rule.key)
                if why:
                    problems.append(f"person:{rule.key} {why}.")
                    continue
                if people is not None and rule.key not in people.users:
                    print(f"Note: {rule.key} is not in the users file (fine for service or agent accounts).")
                offer(rule.key, rule)
    if problems:
        die("Some of what you asked for could not be worked out, so nothing was changed:\n" + "\n".join("  - " + p for p in problems))
    used_everyone = any(r.kind == "everyone" for r in rules)
    return {a: (r.limit, r.label()) for a, (_, r) in best.items()}, used_everyone


def resolve_unlimited(targets, allowance):
    """Turns 'unlimited' into the organisation's current allowance, so it is an explicit, visible number."""
    if not any(t == UNLIMITED for t, _ in targets.values()):
        return targets
    if not allowance:
        die("A rule says 'unlimited', but the organisation's allowance could not be read, so there is no number to use.")
    return {a: (allowance if t == UNLIMITED else t, rule) for a, (t, rule) in targets.items()}


# ----------------------------------------------------------------- deciding what changes

class Row:
    def __init__(self, account_id, target, rule, current, usage, status, reason, warnings):
        self.account_id, self.target, self.rule = account_id, target, rule
        self.current, self.usage = current, usage
        self.status, self.reason, self.warnings = status, reason, warnings


def decide(targets, states, allow_lowering=False, allowance_total=None):
    rows = []
    for account_id, (target, rule) in targets.items():
        rec = states.get(account_id) or {}
        current, usage = rec.get("limit"), rec.get("usage") or 0
        warnings = []
        if target == current:
            status, reason = "already correct", ""
        elif target is not None and current is not None and target < current and not allow_lowering:
            status = "held back"
            reason = f"would lower the limit from {current} to {target}. Use --allow-lowering if that is intended."
        else:
            status, reason = "will change", ""
            if target is not None and usage >= target:
                warnings.append(f"new limit {target} is at or below current usage ({usage}), "
                                f"so this person is blocked straight away until the next reset or a higher limit")
            if target is not None and allowance_total is not None and target > allowance_total:
                warnings.append(f"limit is above the organisation's whole allowance ({allowance_total})")
        rows.append(Row(account_id, target, rule, current, usage, status, reason, warnings))
    return rows


def upload_value(target):
    return "delete" if target is None else str(target)


# ----------------------------------------------------------------- files

def write_upload_files(rows, folder):
    """Writes ui-set-limits.csv (split into numbered files if one would be too big). Returns paths."""
    lines = [f"{r.account_id},{upload_value(r.target)}\n" for r in rows]
    header = ",".join(UPLOAD_HEADER) + "\n"
    files, current, size = [], [], len(header)
    for line in lines:
        if size + len(line) > MAX_FILE_BYTES and current:
            files.append(current)
            current, size = [], len(header)
        current.append(line)
        size += len(line)
    files.append(current)
    paths = []
    for i, chunk in enumerate(files, 1):
        name = "ui-set-limits.csv" if len(files) == 1 else f"ui-set-limits-{i}.csv"
        path = Path(folder) / name
        # Plain UTF-8 with no byte-order mark: the upload page rejects a file whose header does not match exactly.
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(header)
            f.writelines(chunk)
        paths.append(path)
    return paths


def write_review_file(rows, people, folder):
    path = Path(folder) / "review.csv"
    order = {"will change": 0, "held back": 1, "already correct": 2}
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Name", "Email", "Account ID", "Current limit", "Current usage", "New limit",
                    "Set by rule", "What happens", "Why / warnings"])
        for r in sorted(rows, key=lambda r: (order[r.status], r.account_id)):
            u = people.users.get(r.account_id) if people else None
            w.writerow([u.name if u else "", u.email if u else "", r.account_id,
                        "none" if r.current is None else r.current, r.usage,
                        "none" if r.target is None else r.target, r.rule, r.status,
                        "; ".join(([r.reason] if r.reason else []) + r.warnings)])
    return path


def output_folder(args, org_name):
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    folder = Path(args.output_folder) / org_name / stamp
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# ----------------------------------------------------------------- estimates and summary

def estimate_text(seconds):
    if seconds < 90:
        return "about a minute or less"
    return f"about {math.ceil(seconds / 60)} minutes"


def api_time_estimate(changes, removals, rps):
    sets = changes - removals
    requests = math.ceil(changes / READ_GROUP) + math.ceil(sets / WRITE_GROUP) + removals
    return estimate_text(requests / rps if rps else 0)


# ----------------------------------------------------------------- commands

def make_client(args):
    org_id, api_key = get_org_settings(args.org)
    return Client(api_key, requests_per_second=args.requests_per_second), org_id


def load_people(args, needed, rules=(), client=None, org_id=None):
    """Who is in the organisation: from an export file if given, otherwise straight from the directory."""
    if args.users_export:
        return People.from_export(args.users_export)
    if needed:
        try:
            directory_id = find_directory(client, org_id, args.directory_id)
            return people_from_directory(client, org_id, directory_id, rules)
        except ApiError as e:
            die(explain_api_error(e))
    return None


def build_rules(args):
    rules = load_rules_file(args.file) if args.file else []
    rules += rules_from_options(args)
    if not rules:
        die("Say who to include: use --file set-limits.csv, or --everyone, --group NAME or --person EMAIL-OR-ID with --limit.")
    return rules


def work_out_changes(args, only_unset=False):
    """Everything up to, but not including, making changes. Shared by all commands that set limits."""
    rules = build_rules(args)
    needs_people = any(r.kind != "person" or "@" in r.key for r in rules)
    client, org_id = make_client(args)
    people = load_people(args, needs_people, rules, client, org_id)
    targets, used_everyone = resolve_targets(rules, people)
    covered = len(targets)
    print(f"{covered} {'person is' if covered == 1 else 'people are'} covered by what you asked for.")
    try:
        meter = find_meter(client, org_id)
        summary = client.request("GET", f"/v1/orgs/{org_id}/meters/{meter['id']}/summary")[1].get("data") or {}
        states = read_states(client, org_id, meter["id"], targets.keys(), say=print)
    except ApiError as e:
        die(explain_api_error(e))
    allowance = (summary.get("allowance") or {}).get("total")
    if any(t == UNLIMITED for t, _ in targets.values()):
        print(f"'unlimited' means a limit equal to the organisation's allowance, {allowance} today. "
              f"Work it out again if the allowance changes.")
    targets = resolve_unlimited(targets, allowance)
    if only_unset:
        targets = {a: v for a, v in targets.items()
                   if v[0] is not None and (states.get(a) or {}).get("limit") is None}
    rows = decide(targets, states, getattr(args, "allow_lowering", False), allowance)
    return {"client": client, "org_id": org_id, "meter": meter, "people": people, "rows": rows,
            "used_everyone": used_everyone, "allowance": allowance, "covered": covered}


def print_summary(rows, allowance):
    count = lambda s: sum(1 for r in rows if r.status == s)
    changes = [r for r in rows if r.status == "will change"]
    print("\nIf someone matches more than one line, the most specific wins: a line naming the person beats a "
          "group line, and a group line beats 'everyone'. Between groups the highest limit wins "
          "('unlimited' is highest, 'none' lowest).")
    print("People not covered by anything you asked for are never touched.\n")
    print(f"  Will change:      {len(changes)}  ({sum(1 for r in changes if r.target is None)} removals)")
    print(f"  Already correct:  {count('already correct')}")
    print(f"  Held back:        {count('held back')}  (would lower a limit; see review.csv)")
    blocked = sum(1 for r in changes if r.warnings and any("blocked" in w for w in r.warnings))
    if blocked:
        print(f"  WARNING: {blocked} people would be blocked straight away (new limit at or below their usage).")
    if allowance and any(r.target is not None and r.status != "held back" for r in rows):
        total = sum(r.target for r in rows if r.target is not None and r.status != "held back")
        print(f"  Limits for the people above add up to {total}; the organisation's allowance is {allowance}.")


def cmd_ui_set_limits(args):
    """Works out the changes and writes the file to upload in Atlassian Administration. Sends nothing."""
    print("Working out the changes. Nothing will be changed.\n")
    w = work_out_changes(args)
    changes = [r for r in w["rows"] if r.status == "will change"]
    folder = output_folder(args, args.org)
    review = write_review_file(w["rows"], w["people"], folder)
    paths = write_upload_files(changes, folder) if changes else []
    print_summary(w["rows"], w["allowance"])
    print(f"\nReview file:   {review}")
    if not paths:
        print("\nNothing needs to change, so no file to upload was written.")
        return 0
    for p in paths:
        print(f"File to upload: {p}")
    print("\nTo set these limits, upload the file in Atlassian Administration > Usage > Meters > Rovo credits > "
          "Set usage limits. This can take a few hours and you get an email when it is done.")
    removals = sum(1 for r in changes if r.target is None)
    print(f"To set them straight away instead, run the same command with api-set-limits in place of "
          f"ui-set-limits ({api_time_estimate(len(changes), removals, args.requests_per_second)}).")
    print("\nDo not open and re-save the upload file in Excel; it can damage the account IDs. "
          "To change something, change what you asked for and run the command again.")
    return 0


def cmd_api_set_limits(args):
    """Works out the changes, shows them, asks, then sets the limits through the API."""
    print("Working out the changes first.\n")
    w = work_out_changes(args)
    changes = [r for r in w["rows"] if r.status == "will change"]
    folder = output_folder(args, args.org)
    review = write_review_file(w["rows"], w["people"], folder)
    print_summary(w["rows"], w["allowance"])
    print(f"\nReview file:   {review}")
    if not changes:
        print("\nNothing to change.")
        return 0
    removals = sum(1 for r in changes if r.target is None)
    print(f"\nSetting these limits would take {api_time_estimate(len(changes), removals, args.requests_per_second)}.")
    if args.dry_run:
        print("Dry run: nothing was changed. Run again without --dry-run to set these limits.")
        return 0
    if not confirm_changes(len(changes), removals, w["used_everyone"], args.yes):
        print("Stopped. Nothing was changed.")
        return 2
    return apply_rows(w["client"], w["org_id"], w["meter"]["id"], [(r.account_id, r.target) for r in changes], folder)


def cmd_show_limits(args):
    rules = []
    if args.everyone:
        rules.append(Rule("everyone", "", None))
    rules += [Rule("group", g, None) for g in args.group] + [Rule("person", p, None) for p in args.person]
    if not rules:
        die("Say whose limits to show: --person EMAIL-OR-ID, --group NAME or --everyone.")
    needs_people = any(r.kind != "person" or "@" in r.key for r in rules)
    client, org_id = make_client(args)
    people = load_people(args, needs_people, rules, client, org_id)
    targets, _ = resolve_targets(rules, people)
    try:
        meter = find_meter(client, org_id)
        states = read_states(client, org_id, meter["id"], targets.keys(), say=print)
    except ApiError as e:
        die(explain_api_error(e))
    idw = max([len("Account ID")] + [len(a) for a in targets])
    print(f"{'Account ID':<{idw}}  {'Name / email':<36} {'Limit':>8} {'Used':>8} {'Left':>8}  {'Account':<10} State")
    for account_id in sorted(targets):
        rec = states.get(account_id, {})
        u = people.users.get(account_id) if people else None
        who = (u.email or u.name) if u else ""
        limit = "none" if rec.get("limit") is None else rec["limit"]
        left = "" if rec.get("balance") is None else rec["balance"]
        state = {"LIMIT_REACHED": "LIMIT REACHED (blocked)", "WITHIN_LIMIT": "ok"}.get(rec.get("usageState"), "")
        print(f"{account_id:<{idw}}  {who[:36]:<36} {limit!s:>8} {rec.get('usage', 0)!s:>8} {left!s:>8}  {(u.status if u else ('' if people is None else 'not found')):<10} {state}")


def confirm_changes(count, removals, used_everyone, assume_yes):
    big = count > CONFIRM_ABOVE or removals > 0 or used_everyone
    if big:
        print(f"\nThis will change {count} {'person' if count == 1 else 'people'} ({removals} limit {'removal' if removals == 1 else 'removals'})"
              f"{', and the file covers everyone in the organisation' if used_everyone else ''}.")
        answer = ask(f"Type the number {count} to continue, or anything else to stop: ").strip()
        return answer == str(count)
    if assume_yes:
        return True
    return ask(f"\nChange {count} {'person' if count == 1 else 'people'} now? (y/n): ").strip().lower() in ("y", "yes")


def write_attention_file(folder, problems):
    path = Path(folder) / "needs-attention.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Account ID", "Wanted limit", "Problem"])
        w.writerows(problems)
    return path


def apply_rows(client, org_id, meter_id, todo, folder):
    """Sets or removes the limits in `todo` [(accountId, limit or None)], then checks each one took effect."""
    sets = [(a, t) for a, t in todo if t is not None]
    removals = [(a, t) for a, t in todo if t is None]
    problems, done = [], 0
    try:
        for group in chunked(sets, WRITE_GROUP):
            try:
                outcome = set_limits(client, org_id, meter_id, group)
            except ApiError as e:
                if e.status in (401, 403):
                    raise
                outcome = {a: e.detail() for a, _ in group}
            for a, t in group:
                if outcome.get(a):
                    problems.append((a, t, outcome[a]))
            done += len(group)
            print(f"  Set limits: {done} of {len(sets)}")
        for n, (a, t) in enumerate(removals, 1):
            why = remove_limit(client, org_id, meter_id, a)
            if why:
                problems.append((a, "delete", why))
            if n % 50 == 0 or n == len(removals):
                print(f"  Removed limits: {n} of {len(removals)}")
        failed = {a for a, _, _ in problems}
        print("Checking the result...")
        remaining = [(a, t) for a, t in todo if a not in failed]
        for attempt in range(3):
            if not remaining:
                break
            if attempt:
                time.sleep(3)   # changes can take a few seconds to show up
            fresh = read_states(client, org_id, meter_id, [a for a, _ in remaining])
            remaining = [(a, t) for a, t in remaining if (fresh.get(a) or {}).get("limit") != t]
        for a, t in remaining:
            problems.append((a, upload_value(t), "The limit did not match after setting it. Run the same command again to check."))
    except ApiError as e:
        die(explain_api_error(e))
    ok = len(todo) - len({a for a, _, _ in problems})
    print(f"\nDone. {ok} changed, {len(problems)} need attention.")
    if problems:
        out = write_attention_file(folder, problems)
        print(f"See {out} for who and why. Run the same command again to retry only what is still wrong.")
        return 1
    return 0


def cmd_fill_in_missing(args):
    """Gives the limit to people who have no limit yet. Safe to run every day without anyone watching."""
    print(f"{now_utc():%Y-%m-%d %H:%M} UTC: looking for people without a limit. "
          f"People who already have a limit are never touched.")
    w = work_out_changes(args, only_unset=True)
    rows = w["rows"]
    print(f"{len(rows)} of them {'has' if len(rows) == 1 else 'have'} no limit yet.")
    if not rows:
        print("Nothing to do.")
        return 0
    if len(rows) > args.max_people:
        print(f"Stopped without changing anything: {len(rows)} people need a limit, which is more than the "
              f"safety limit of {args.max_people}. If that is expected (for example the first run), run again "
              f"with --max-people {len(rows)}.")
        return 2
    folder = output_folder(args, args.org)
    write_review_file(rows, w["people"], folder)
    return apply_rows(w["client"], w["org_id"], w["meter"]["id"], [(r.account_id, r.target) for r in rows], folder)


def redact(text):
    return re.sub(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+)", r"\1***@\2", text)


def cmd_check_setup(args):
    client, org_id = make_client(args)
    lines = []

    def show(text=""):
        print(text)
        lines.append(redact(text))

    try:
        _, org = client.request("GET", f"/v1/orgs/{org_id}")
        show(f"Organisation: {(org.get('data') or {}).get('attributes', {}).get('name', '(name not shown)')}")
    except ApiError as e:
        die(explain_api_error(e))

    show("\nCredits meter (needed to read and set limits):")
    try:
        meter = find_meter(client, org_id)
        show(f"  Found. Limits are supported. Usage resets on: {meter.get('resetDate') or 'not known yet'}.")
        payg = meter.get("payAsYouGo") or {}
        show(f"  Pay as you go: {'on' if payg.get('enabled') else 'off'}"
             f"{'' if payg.get('limit') is None else f' (limit {payg['limit']})'}.")
        data = client.request("GET", f"/v1/orgs/{org_id}/meters/{meter['id']}/summary")[1].get("data") or {}
        show(f"  Organisation allowance: {(data.get('allowance') or {}).get('total')}; "
             f"used so far this cycle: {(data.get('usage') or {}).get('total')}.")
    except SystemExit as e:
        show(f"  Not available: {e.code}")
        show("  Groups and people can still be checked below.")
    except ApiError as e:
        show(f"  Not available: {explain_api_error(e)}")
        show("  Groups and people can still be checked below.")

    show("\nDirectory (people and groups):")
    try:
        _, resp = client.request("GET", f"/v2/orgs/{org_id}/directories")
        directories = resp.get("data") or []
        show(f"  {len(directories)} director{'y' if len(directories) == 1 else 'ies'}: "
             + ", ".join(f"{d.get('name')} ({d.get('directoryId')})" for d in directories))
        directory_id = args.directory_id or (directories[0]["directoryId"] if len(directories) == 1 else None)
        if not directory_id:
            show("  Run again with --directory-id to choose one.")
        else:
            base = f"/v2/orgs/{org_id}/directories/{directory_id}"
            groups = list(_pages(client, f"{base}/groups/search", {}))
            synced = [g for g in groups if g.get("externalSynced")]
            show(f"  {len(groups)} groups: {len(groups) - len(synced)} created in Atlassian (local), "
                 f"{len(synced)} synced from an identity provider.")
            show("  Synced groups: " + (", ".join(g["name"] for g in synced[:20]) or "none")
                 + (" ..." if len(synced) > 20 else ""))
            for name in args.group:
                matches = [g for g in groups if name.lower() in (g.get("name", "").lower(), g.get("id", "").lower())]
                if not matches:
                    show(f"  Group '{name}': not found.")
                    continue
                for g in matches:
                    members = list(_pages(client, f"{base}/users/search", {"groupIds": [g["id"]]}))
                    active = sum(1 for m in members if m.get("status") == "active")
                    show(f"  Group '{g['name']}' ({'synced from an identity provider' if g.get('externalSynced') else 'local'}): "
                         f"{len(members)} members found through the directory, {active} of them active. "
                         f"Compare this with the member count shown for the group in Atlassian Administration.")
            if not args.group:
                show("  Add --group NAME to count the members of a group and compare with the admin site.")
    except ApiError as e:
        show(f"  Failed: {e.detail()}")
    folder = Path(args.output_folder)
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / "check-setup-report.md"
    report.write_text("# check-setup report (emails hidden)\n\n```\n" + "\n".join(lines) + "\n```\n")
    print(f"\nSaved a copy (emails hidden) to {report}")


# ----------------------------------------------------------------- command line

def build_parser():
    p = argparse.ArgumentParser(prog="usage_limits.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--org", default="default",
                        help="A name for this customer organisation; used to find the saved settings (default: default).")
        sp.add_argument("--requests-per-second", type=float, default=DEFAULT_RPS,
                        help=f"How fast to talk to Atlassian (default {DEFAULT_RPS}). Lower it if you see slow-down messages.")
        sp.add_argument("--output-folder", default="output", help="Where to write files (default: output).")

    def who(sp):
        sp.add_argument("--directory-id", help="Which directory to look people up in (only needed if the organisation has more than one).")
        sp.add_argument("--users-export", metavar="FILE",
                        help="Optional. Use the 'Export users' file from Atlassian Administration instead of looking people up online.")
        sp.add_argument("--everyone", action="store_true", help="Include every active person in the organisation.")
        sp.add_argument("--group", action="append", default=[], metavar="NAME", help="Include everyone in this group (repeatable).")
        sp.add_argument("--person", action="append", default=[], metavar="EMAIL-OR-ID", help="Include one person (repeatable).")

    sp = sub.add_parser("check-setup", help="Test the connection and show what the organisation looks like.")
    common(sp)
    sp.add_argument("--directory-id", help="Which directory to check (only needed if there is more than one).")
    sp.add_argument("--group", action="append", default=[], metavar="NAME",
                    help="Count the members of this group, to compare with the admin site (repeatable).")
    sp.set_defaults(func=cmd_check_setup)

    def limits_args(sp):
        sp.add_argument("--file", metavar="FILE",
                        help="A set-limits file (columns: who,limit) instead of --everyone/--group/--person and --limit. "
                             "Start from templates/set-limits.csv.")
        sp.add_argument("--limit", help="The limit for everyone chosen with --everyone/--group/--person: a whole number "
                                        "of 25 or more, 'unlimited' (the organisation's allowance), or 'none' to remove limits.")

    sp = sub.add_parser("show-limits", help="Show current limits and usage. Changes nothing.")
    common(sp)
    who(sp)
    sp.set_defaults(func=cmd_show_limits)

    sp = sub.add_parser("ui-set-limits", help="Work out the changes and write a file to upload in Atlassian "
                                              "Administration. Sends nothing to Atlassian.")
    common(sp)
    who(sp)
    limits_args(sp)
    sp.add_argument("--allow-lowering", action="store_true",
                    help="Also lower limits that are currently higher. Without this they are held back.")
    sp.set_defaults(func=cmd_ui_set_limits)

    sp = sub.add_parser("api-set-limits", help="Work out the changes, show them, ask, then set the limits straight away.")
    common(sp)
    who(sp)
    limits_args(sp)
    sp.add_argument("--allow-lowering", action="store_true",
                    help="Also lower limits that are currently higher. Without this they are held back.")
    sp.add_argument("--dry-run", action="store_true", help="Show what would change and stop. Changes nothing.")
    sp.add_argument("--yes", action="store_true", help="Skip the yes/no question for small runs.")
    sp.set_defaults(func=cmd_api_set_limits)

    sp = sub.add_parser("fill-in-missing", help="Give a limit to people who do not have one yet (for example new joiners). "
                                                  "Changes nobody who already has a limit, so it is safe to run every day.")
    common(sp)
    who(sp)
    limits_args(sp)
    sp.add_argument("--max-people", type=int, default=100,
                    help="Safety stop: do nothing if more than this many people need a limit (default 100).")
    sp.set_defaults(func=cmd_fill_in_missing)

    sp = sub.add_parser("forget-keys", help="Remove the saved organisation ID and API key.")
    sp.add_argument("--org", default="default")
    sp.set_defaults(func=lambda a: forget_keys(a.org))
    return p


class Tee:
    """Passes everything printed on to the screen and also to the run log."""

    def __init__(self, screen, log):
        self.screen, self.log = screen, log

    def write(self, text):
        self.screen.write(text)
        self.log.write(text)
        return len(text)

    def flush(self):
        self.screen.flush()
        self.log.flush()

    def __getattr__(self, name):
        return getattr(self.screen, name)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    args = build_parser().parse_args(argv)
    log = None
    if getattr(args, "org", None) and hasattr(args, "output_folder"):
        folder = Path(args.output_folder) / args.org
        folder.mkdir(parents=True, exist_ok=True)
        log = open(folder / "run-log.txt", "a", encoding="utf-8")
        log.write(f"\n===== {now_utc():%Y-%m-%d %H:%M:%S} UTC  usage_limits.py {' '.join(argv)}\n")
    screen = sys.stdout
    if log:
        sys.stdout = Tee(screen, log)
    try:
        code = args.func(args)
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on; anything already done is skipped.")
        return 2
    except EOFError:
        print("\nThe tool needed an answer but nobody could give one here (for example a missing saved key, or a "
              "question in a scheduled run). Save the settings first with check-setup, or set the "
              "ROVO_ORG_ID and ROVO_ORG_API_KEY environment variables.")
        return 2
    except SystemExit as e:
        if log and isinstance(e.code, str):
            log.write(e.code + "\n")
        raise
    finally:
        sys.stdout = screen
        if log:
            log.close()
    return code or 0


if __name__ == "__main__":
    sys.exit(main())
