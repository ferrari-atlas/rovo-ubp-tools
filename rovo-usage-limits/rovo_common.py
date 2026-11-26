"""
Shared helpers for the Rovo admin tools: web requests with automatic retries and
pacing, and saved credentials (macOS Keychain, with a prompt fallback elsewhere).

Standard library only (Python 3.9+).
"""

import getpass
import json
import os
import random
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

IS_MAC = sys.platform == "darwin"
MAX_RETRIES = 5            # per request, for "slow down" and temporary server errors
MAX_WAIT_SECONDS = 120     # never wait longer than this between retries
RETRY_STATUSES = (429, 500, 502, 503, 504)


# ------------------------------------------------------------------ web requests

class ApiError(Exception):
    """A request failed for good (after retries). `status` is None for network errors."""

    def __init__(self, status, body, message):
        super().__init__(message)
        self.status = status
        self.body = body

    def detail(self):
        """A short, readable reason taken from the API's error body when there is one."""
        try:
            data = json.loads(self.body)
        except (TypeError, ValueError):
            return str(self)
        if isinstance(data, dict):
            err = data.get("error") if isinstance(data.get("error"), dict) else data
            parts = [str(err[k]) for k in ("title", "detail") if err.get(k)]
            kind = str(err.get("type", "")).rstrip("/").split("/")[-1]
            if kind:
                parts.insert(0, kind)
            if parts:
                return ": ".join(parts)
        return str(self)


def urllib_transport(method, url, headers, data):
    """Send one request. Returns (status, headers, body_bytes). Network problems raise."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class Client:
    """Talks to the Atlassian admin API with an organisation API key.

    Paces itself (requests_per_second; 0 means no pacing), waits and retries when the
    API asks it to slow down (HTTP 429, honouring X-Retry-After) and on temporary
    server errors. Every write this tool makes sets an absolute value, so retrying
    is always safe.
    """

    def __init__(self, api_key, base="https://api.atlassian.com/admin",
                 requests_per_second=3.0, transport=urllib_transport,
                 sleep=time.sleep, clock=time.monotonic, log=print):
        self.api_key = api_key
        self.base = base.rstrip("/")
        self.min_gap = (1.0 / requests_per_second) if requests_per_second else 0.0
        self.transport, self.sleep, self.clock, self.log = transport, sleep, clock, log
        self._next_time = 0.0
        self.request_count = 0

    def _pace(self):
        if self.min_gap:
            wait = self._next_time - self.clock()
            if wait > 0:
                self.sleep(wait)
            self._next_time = max(self.clock(), self._next_time) + self.min_gap

    @staticmethod
    def _retry_wait(attempt, headers):
        lowered = {k.lower(): v for k, v in (headers or {}).items()}
        for name in ("x-retry-after", "retry-after"):
            if name in lowered:
                try:
                    return min(float(lowered[name]), MAX_WAIT_SECONDS)
                except ValueError:
                    break  # a date rather than a number of seconds; use the default wait
        return min(2 ** attempt + random.uniform(0, 1), MAX_WAIT_SECONDS)

    def request(self, method, path, body=None, ok=(200,)):
        """Returns (status, parsed_json). Raises ApiError if the status is not in `ok`."""
        url = path if path.startswith("http") else self.base + path
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        for attempt in range(MAX_RETRIES + 1):
            self._pace()
            self.request_count += 1
            try:
                status, resp_headers, raw = self.transport(method, url, headers, data)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                if attempt < MAX_RETRIES:
                    wait = self._retry_wait(attempt, None)
                    self.log(f"    Network problem ({getattr(e, 'reason', e)}). Trying again in {wait:.0f}s.")
                    self.sleep(wait)
                    continue
                raise ApiError(None, "", f"Network problem: {getattr(e, 'reason', e)}")
            text = raw.decode(errors="replace") if raw else ""
            if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                wait = self._retry_wait(attempt, resp_headers)
                why = "The service asked us to slow down" if status == 429 else f"Temporary error (HTTP {status})"
                self.log(f"    {why}. Waiting {wait:.0f}s and trying again.")
                self.sleep(wait)
                continue
            if status in ok:
                try:
                    return status, (json.loads(text) if text.strip() else {})
                except ValueError:
                    raise ApiError(status, text, f"The service sent an unreadable answer for {method} {path}")
            raise ApiError(status, text, f"HTTP {status} for {method} {path}: {text[:300]}")
        raise ApiError(None, "", "Retries used up")  # not reached


# ------------------------------------------------------------------ saved credentials

def kc_get(service, account):
    if not IS_MAC:
        return None
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def kc_save_secret(service, account, value):
    """Saves a secret to the login Keychain without putting it on the command line.

    The secret is sent to `security -i` through a pipe. (The built-in prompt of
    `security add-generic-password -w` cuts values off at 128 characters, which
    breaks long API keys, so it is not used.) The saved value is read back and
    compared, so a cut-off key is caught immediately.
    """
    def quoted(text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    line = f"add-generic-password -U -s {quoted(service)} -a {quoted(account)} -w {quoted(value)}\n"
    r = subprocess.run(["security", "-i"], input=line, text=True, capture_output=True)
    if r.returncode != 0:
        sys.exit(f"Could not save '{account}' to the Keychain.")
    if kc_get(service, account) != value:
        kc_delete(service, account)
        sys.exit(f"The Keychain did not keep the whole value for '{account}' (nothing was saved). "
                 f"Set the ROVO_ORG_API_KEY environment variable instead.")


def kc_save_value(service, account, value):
    """Only for values that are not secret (for example an organisation ID)."""
    r = subprocess.run(["security", "add-generic-password", "-U", "-s", service, "-a", account,
                        "-w", value], capture_output=True)
    if r.returncode != 0:
        sys.exit(f"Could not save '{account}' to the Keychain.")


def kc_delete(service, account):
    if IS_MAC:
        subprocess.run(["security", "delete-generic-password", "-s", service, "-a", account],
                       capture_output=True)


def prompt_secret(label):
    return getpass.getpass(f"{label} (hidden): ").strip()
