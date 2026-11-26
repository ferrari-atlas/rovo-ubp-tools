#!/usr/bin/env python3
"""
Add an "Agent Name" column to a Rovo credits usage CSV export.

The export only contains agent IDs. This script looks up each agent's display
name via the Rovo Public Agents API (2LO OAuth) and writes a copy of the CSV
with an extra "Agent Name" column next to "Agent".

Usage (run from the folder that holds the CSV):
    python3 add_agent_names.py                 # uses the newest *.csv in the folder
    python3 add_agent_names.py usage.csv       # or name the file explicitly
    python3 add_agent_names.py --reset-credentials

Credentials (service account OAuth client ID / secret):
  - Env vars ROVO_CLIENT_ID / ROVO_CLIENT_SECRET win if set.
  - On macOS the first run prompts and stores them in the login Keychain
    (via the built-in `security` tool); later runs reuse them silently.
  - On other platforms nothing is stored; you are prompted on every run.

API behaviour handled:
  - Pagination: GET /rovo/v1/agents?maxResults=50&nextPageToken=... (50 is the
    API maximum) until no nextPageToken is returned.
  - Rate limiting / transient errors: HTTP 429 and 5xx, timeouts and network
    errors are retried with backoff, honouring the Retry-After header.
  - Token expiry: tokens last ~1 hour; a 401 triggers one token refresh.

Performance: the agent list is paged once per site and stops early when every
ID in the CSV has been seen. IDs not in the list (deactivated agents, Rovo
Chat) are looked up by ID in parallel (MAX_WORKERS at a time).

Requires: Python 3.9+. No third-party packages.
"""

import argparse
import csv
import getpass
import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

KEYCHAIN_SERVICE = os.environ.get("ROVO_KEYCHAIN_SERVICE", "rovo-usage-agent-name-lookup")
IS_MAC = sys.platform == "darwin"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"
PAGE_SIZE = 50          # API rejects maxResults > 50
MAX_RETRIES = 5         # per request, for 429 / 5xx / network errors
MAX_BACKOFF = 60        # seconds
MAX_WORKERS = 5         # parallel by-ID lookups; modest to stay clear of rate limits
OUTPUT_SUFFIX = "_with_agent_names"
AGENT_COL = "Agent"
SITE_COL = "Site Name"
NAME_COL = "Agent Name"
NOT_FOUND_LABEL = "Not found in API"
DEACTIVATED_LABEL = "Deactivated agent (name unavailable)"
SITE_FAILED_LABEL = "Site lookup failed"
LOOKUP_ERROR_LABEL = "Lookup error (re-run to retry)"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


# ---------------------------------------------------------------- credentials

def _kc_get(account):
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", account, "-w"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def _kc_set(account):
    # "-w" as the last option with no value makes `security` prompt for the
    # secret itself, so it never appears in argv / ps / shell history.
    r = subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE,
                        "-a", account, "-w"])
    if r.returncode != 0:
        sys.exit(f"Could not save '{account}' to the Keychain.")


def get_credentials():
    cid, secret = os.environ.get("ROVO_CLIENT_ID"), os.environ.get("ROVO_CLIENT_SECRET")
    if cid and secret:
        return {"client_id": cid, "client_secret": secret}
    if IS_MAC:
        cid, secret = _kc_get("client_id"), _kc_get("client_secret")
        if cid and secret:
            return {"client_id": cid, "client_secret": secret}
        print("No stored credentials found. Enter the service account OAuth 2.0 credentials")
        print("(Atlassian Administration > Directory > Service accounts > Create credentials,")
        print("scope read:agent:rovo). macOS will prompt for each value; they are saved to your")
        print("login Keychain.\n")
        print("Client ID:")
        _kc_set("client_id")
        print("Client secret:")
        _kc_set("client_secret")
        creds = {"client_id": _kc_get("client_id"), "client_secret": _kc_get("client_secret")}
        if not all(creds.values()):
            sys.exit("Could not read credentials back from the Keychain.")
        print("Saved to Keychain.\n")
        return creds
    print("Enter the service account OAuth 2.0 credentials (not stored on this platform).")
    return {"client_id": input("Client ID: ").strip(),
            "client_secret": getpass.getpass("Client secret (hidden): ").strip()}


def reset_credentials():
    if not IS_MAC:
        print("Nothing is stored on this platform.")
        return
    for account in ("client_id", "client_secret"):
        subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", account], capture_output=True)
    print("Stored credentials removed.")


# ------------------------------------------------------------------ HTTP / API

class ApiError(Exception):
    """A request failed for good (after retries). `status` is None for network errors."""

    def __init__(self, status, body, message):
        super().__init__(message)
        self.status, self.body = status, body


def _retry_delay(attempt, retry_after=None):
    if retry_after:
        try:
            return min(float(retry_after), MAX_BACKOFF)
        except ValueError:
            pass  # HTTP-date form; fall through to exponential backoff
    return min(2 ** attempt + random.uniform(0, 1), MAX_BACKOFF)


def http_json(url, method="GET", headers=None, body=None):
    """JSON request with retries on 429 / 5xx / network errors. Raises ApiError."""
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode(errors="replace")
            if (e.code == 429 or e.code >= 500) and attempt < MAX_RETRIES:
                delay = _retry_delay(attempt, e.headers.get("Retry-After"))
                kind = "rate limited" if e.code == 429 else f"HTTP {e.code}"
                print(f"    {kind}; retrying in {delay:.0f}s ({attempt + 1}/{MAX_RETRIES})")
                time.sleep(delay)
                continue
            raise ApiError(e.code, err_body, f"HTTP {e.code}: {err_body[:300]}")
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            if attempt < MAX_RETRIES:
                delay = _retry_delay(attempt)
                print(f"    network error ({getattr(e, 'reason', e)}); retrying in {delay:.0f}s")
                time.sleep(delay)
                continue
            raise ApiError(None, "", f"network error: {getattr(e, 'reason', e)}")
        except json.JSONDecodeError:
            raise ApiError(None, "", f"non-JSON response from {url}")
    raise ApiError(None, "", "retries exhausted")  # not reached


class AgentsApi:
    """Rovo Public Agents API client with token caching and refresh-on-401."""

    def __init__(self, creds):
        self.creds = creds
        self.token = None
        self.token_expires = 0.0
        self._lock = threading.Lock()  # lookups run in parallel threads

    def _ensure_token(self, stale=None):
        """Fetch a token if none, expired, or still equal to the `stale` one that got a 401."""
        with self._lock:
            if (not self.token or time.time() >= self.token_expires
                    or (stale is not None and self.token == stale)):
                self._fetch_token()
            return self.token

    def _fetch_token(self):
        try:
            resp = http_json(TOKEN_URL, "POST", body={
                "grant_type": "client_credentials",
                "client_id": self.creds["client_id"],
                "client_secret": self.creds["client_secret"],
            })
        except ApiError as e:
            if e.status in (400, 401, 403):
                sys.exit(f"Token request rejected (HTTP {e.status}). Check the client ID/secret; "
                         "re-enter them with --reset-credentials.")
            sys.exit(f"Could not get an OAuth token from auth.atlassian.com ({e}).")
        if "access_token" not in resp:
            sys.exit(f"Token response did not include an access_token: {str(resp)[:300]}")
        scopes = resp.get("scope", "")
        if "read:agent:rovo" not in scopes.split():
            print(f"WARNING: token scopes are '{scopes}' - read:agent:rovo is required.")
        self.token = resp["access_token"]
        # Refresh a minute early to avoid using a token mid-expiry.
        self.token_expires = time.time() + int(resp.get("expires_in", 3600)) - 60

    def get(self, url):
        token = self._ensure_token()
        try:
            return http_json(url, headers={"Authorization": f"Bearer {token}"})
        except ApiError as e:
            if e.status != 401:
                raise
            token = self._ensure_token(stale=token)  # per the docs, 401 = token expired
            return http_json(url, headers={"Authorization": f"Bearer {token}"})

    def list_agents(self, site, wanted=frozenset()):
        """Return ({agent_uuid: display_name or None}, complete) for the site's agents.

        Stops paging early once every ID in `wanted` has been seen, so large
        sites don't need every page fetched. `complete` is False in that case.
        """
        base = f"https://{site}.atlassian.net/gateway/api/rovo/v1/agents"
        names, page_token, seen_tokens = {}, None, set()
        while True:
            params = {"maxResults": PAGE_SIZE}
            if page_token:
                params["nextPageToken"] = page_token
            resp = self.get(f"{base}?{urllib.parse.urlencode(params)}")
            agents = resp.get("agents") or []
            for a in agents:
                aid = agent_id_from_value(a.get("id"))
                if aid:
                    names[aid] = a.get("name") or None
            page_token = resp.get("nextPageToken")
            if not page_token or not agents or page_token in seen_tokens:
                return names, True
            if wanted and wanted <= names.keys():
                return names, False
            seen_tokens.add(page_token)  # guard against a server that repeats a token

    def get_agent_name(self, site, agent_id):
        """Single lookup. Returns a name, DEACTIVATED_LABEL, or None if not found."""
        url = f"https://{site}.atlassian.net/gateway/api/rovo/v1/agents/{agent_id}"
        try:
            resp = self.get(url)
        except ApiError as e:
            if e.status in (400, 403, 404):
                if "archived.agent" in e.body:
                    return DEACTIVATED_LABEL
                return None
            raise
        agent = resp.get("agent") or resp
        name = agent.get("name") or None
        if name and agent.get("creatorType") == "ROVO_CHAT":
            name = f"{name} (Rovo Chat)"  # from the API's own field, not a hardcoded ID
        return name


# ------------------------------------------------------------------------ CSV

def agent_id_from_value(value):
    """The export holds a bare UUID, but tolerate an ARI (.../agent/<uuid>)."""
    m = UUID_RE.search(value or "")
    return m.group(0).lower() if m else None


def normalise_site(value):
    """'acme', 'acme.atlassian.net', 'https://acme.atlassian.net/' -> 'acme'. None if invalid."""
    s = (value or "").strip().lower()
    s = re.sub(r"^https?://", "", s).split("/")[0]
    s = re.sub(r"\.atlassian\.net$", "", s)
    return s if SITE_RE.match(s) else None


def pick_input_file(arg):
    if arg:
        p = Path(arg)
        if not p.is_file():
            sys.exit(f"File not found: {p}")
        return p
    candidates = [p for p in Path.cwd().glob("*.csv") if OUTPUT_SUFFIX not in p.stem]
    if not candidates:
        sys.exit("No .csv file found in the current directory.")
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    if len(candidates) > 1:
        print(f"Multiple CSVs found; using the most recent: {newest.name}")
    return newest


def resolve_site(api, site, ids, lookup):
    """Fill lookup[(site, id)] for every id on one site. Never raises on API errors."""
    try:
        listed, complete = api.list_agents(site, wanted=frozenset(ids))
    except ApiError as e:
        print(f"  {site}: agent list failed ({e})")
        if e.status == 403:
            print("    403 = service account lacks access to this site / Rovo product.")
        elif e.status == 404:
            print("    404 = site not allowlisted for the API, or Site Name is not its URL prefix.")
        for aid in ids:
            lookup[(site, aid)] = SITE_FAILED_LABEL
        return

    def lookup_one(aid):
        try:
            return aid, api.get_agent_name(site, aid)
        except ApiError as e:
            print(f"    {aid}: lookup failed ({e})")
            return aid, LOOKUP_ERROR_LABEL

    # IDs not in the active list (deactivated, Rovo Chat, or listed without a
    # name) are looked up individually, in parallel.
    names = {aid: listed.get(aid) for aid in ids}
    missing = [aid for aid, n in names.items() if not n]
    if missing:
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(missing))) as pool:
            names.update(pool.map(lookup_one, missing))

    resolved = deactivated = errors = 0
    for aid, name in names.items():
        if name == DEACTIVATED_LABEL:
            deactivated += 1
        elif name == LOOKUP_ERROR_LABEL:
            errors += 1
        elif name:
            resolved += 1
        lookup[(site, aid)] = name or NOT_FOUND_LABEL
    not_found = len(ids) - resolved - deactivated - errors
    listed_desc = f"{len(listed)} agents listed" + ("" if complete else " (stopped early)")
    print(f"  {site}: {listed_desc}, {len(missing)} looked up by ID; of {len(ids)} IDs in the CSV: "
          f"{resolved} resolved, {deactivated} deactivated, {not_found} not found, {errors} errors.")


def main():
    ap = argparse.ArgumentParser(description="Add agent display names to a Rovo credits CSV.")
    ap.add_argument("csv_file", nargs="?", help="CSV to process (default: newest *.csv in cwd)")
    ap.add_argument("--reset-credentials", action="store_true", help="delete stored credentials and exit")
    args = ap.parse_args()

    if args.reset_credentials:
        reset_credentials()
        return

    src = pick_input_file(args.csv_file)
    with open(src, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    for col in (AGENT_COL, SITE_COL):
        if col not in fields:
            sys.exit(f"Column '{col}' not found in {src.name}. Found: {', '.join(fields)}")

    # Agent IDs needed, grouped by (normalised) site
    needed, bad_sites = {}, set()
    for r in rows:
        aid = agent_id_from_value(r.get(AGENT_COL))
        if not aid:
            continue
        site = normalise_site(r.get(SITE_COL))
        if site:
            needed.setdefault(site, set()).add(aid)
        else:
            bad_sites.add(r.get(SITE_COL) or "")
    total_ids = sum(len(v) for v in needed.values())
    print(f"{src.name}: {len(rows)} rows, {total_ids} distinct agent IDs across {len(needed)} site(s).")
    if bad_sites:
        print(f"  Skipping rows with an unusable Site Name: {sorted(bad_sites)}")

    lookup = {}  # (site, agent_id) -> label
    if needed:
        api = AgentsApi(get_credentials())
        for site, ids in needed.items():
            resolve_site(api, site, ids, lookup)

    failure_labels = {SITE_FAILED_LABEL, LOOKUP_ERROR_LABEL, NOT_FOUND_LABEL}
    if needed and all(v in failure_labels for v in lookup.values()):
        sys.exit("\nNo agent names could be resolved, so no output file was written.")

    # Output column goes directly after "Agent"; reuse it if the input already has one.
    out_fields = fields[:]
    if NAME_COL not in out_fields:
        out_fields.insert(out_fields.index(AGENT_COL) + 1, NAME_COL)
    for r in rows:
        raw = r.get(AGENT_COL) or ""
        aid = agent_id_from_value(raw)
        site = normalise_site(r.get(SITE_COL))
        if not aid:
            # Empty, or a built-in agent key (e.g. "twg", "release_notes_drafter_agent")
            # that is not in the API; keep the key so the row still says something.
            r[NAME_COL] = raw
        elif not site:
            r[NAME_COL] = SITE_FAILED_LABEL
        else:
            r[NAME_COL] = lookup.get((site, aid), NOT_FOUND_LABEL)

    stem = src.stem if src.stem.endswith(OUTPUT_SUFFIX) else f"{src.stem}{OUTPUT_SUFFIX}"
    dst = src.with_name(f"{stem}{src.suffix}")
    with open(dst, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {dst}")


if __name__ == "__main__":
    main()
