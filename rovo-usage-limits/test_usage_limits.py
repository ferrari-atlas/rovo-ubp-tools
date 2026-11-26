"""Tests for usage_limits.py using a fake Atlassian API. Run: python3 -m unittest -v"""

import contextlib
import io
import json
import re
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import rovo_common as rc
import usage_limits as ul

ORG = "org-1"
METER = "meter-1"


def acct(n):
    return f"{n:024x}"   # a 24-character hex account ID


class FakeApi:
    """Behaves like the Meters API closely enough to test against."""

    def __init__(self, limits=None, usage=None):
        self.limits = dict(limits or {})
        self.usage = dict(usage or {})
        self.calls = []
        self.fail_first_with_429 = False
        self.reject = {}            # accountId -> (status, type) for batch set rows
        self.ignore_sets = set()    # accountIds whose set silently does nothing
        self.sets_seen = []

    def record(self, a):
        lim = self.limits.get(a)
        use = self.usage.get(a, 0)
        return {"accountId": a, "limit": lim, "usage": use,
                "balance": None if lim is None else max(lim - use, 0),
                "usageState": "LIMIT_REACHED" if lim is not None and use >= lim else "WITHIN_LIMIT"}

    def __call__(self, method, url, headers, data):
        path = url.split("/admin", 1)[1]
        body = json.loads(data) if data else None
        self.calls.append((method, path))
        if self.fail_first_with_429:
            self.fail_first_with_429 = False
            return 429, {"X-Retry-After": "7"}, b""
        out = lambda status, obj: (status, {}, json.dumps(obj).encode())
        if method == "GET" and path.startswith(f"/v1/orgs/{ORG}/meters?key="):
            return out(200, {"data": [{"id": METER, "key": "rovo-credits", "limits": {"supported": True},
                                       "resetDate": "2027-01-04T00:00:00Z", "payAsYouGo": {"enabled": False, "limit": None}}]})
        if method == "GET" and path.endswith("/summary"):
            return out(200, {"data": {"allowance": {"total": 100000}, "usage": {"total": 5}, "resetDate": None}})
        if method == "POST" and path.endswith("/usage/search"):
            ids = body["filters"]["accountIds"]
            assert 1 <= len(ids) <= 100
            return out(200, {"data": [self.record(a) for a in ids]})
        if method == "PUT" and path.endswith("/limits"):
            rows = body["rows"]
            assert 1 <= len(rows) <= 50
            assert len({r["accountId"] for r in rows}) == len(rows)
            results = []
            for r in rows:
                a = r["accountId"]
                self.sets_seen.append(a)
                if a in self.reject:
                    status, kind = self.reject[a]
                    results.append({"accountId": a, "status": "FAILURE",
                                    "error": {"type": f"https://x/problems/{kind}", "status": status, "detail": "nope"}})
                else:
                    if a not in self.ignore_sets:
                        self.limits[a] = r["limit"]
                    results.append({"accountId": a, "status": "SUCCESS", "result": {"limit": r["limit"]}})
            return out(207, {"data": results})
        if method == "DELETE" and "/limits/" in path:
            a = path.rsplit("/", 1)[1]
            if a in self.limits:
                del self.limits[a]
                return 204, {}, b""
            return 404, {}, json.dumps({"type": "https://x/problems/limit-not-found"}).encode()
        raise AssertionError(f"unexpected call {method} {path}")


def make_client(api, **kw):
    sleeps = []
    c = rc.Client("key", requests_per_second=0, transport=api, sleep=sleeps.append, log=lambda *_: None, **kw)
    c.sleeps = sleeps
    return c


class ClientTests(unittest.TestCase):
    def test_waits_for_retry_after_header_then_succeeds(self):
        api = FakeApi()
        api.fail_first_with_429 = True
        client = make_client(api)
        client.request("GET", f"/v1/orgs/{ORG}/meters?key=rovo-credits")
        self.assertEqual(client.sleeps, [7.0])
        self.assertEqual(len(api.calls), 2)

    def test_bad_key_gives_plain_message(self):
        def transport(*_):
            return 401, {}, b"{}"
        client = rc.Client("bad", requests_per_second=0, transport=transport, sleep=lambda s: None)
        with self.assertRaises(rc.ApiError) as cm:
            client.request("GET", "/v1/orgs/x")
        self.assertIn("API key", ul.explain_api_error(cm.exception))

    def test_meters_route_missing_gives_plain_message(self):
        def transport(*_):
            return 404, {}, b'{"status":404,"error":"Not Found","message":"Request failed to match any route"}'
        client = rc.Client("k", requests_per_second=0, transport=transport, sleep=lambda s: None)
        with self.assertRaises(SystemExit) as cm:
            ul.find_meter(client, ORG)
        self.assertIn("not switched on", str(cm.exception))

    def test_pacing_spaces_requests(self):
        now = [0.0]
        sleeps = []
        c = rc.Client("k", requests_per_second=2, transport=FakeApi(), sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)),
                      clock=lambda: now[0])
        for _ in range(3):
            c.request("GET", f"/v1/orgs/{ORG}/meters?key=rovo-credits")
        self.assertAlmostEqual(sum(sleeps), 1.0, places=6)   # 3 requests at 2 per second: gaps of 0.5s


class RuleTests(unittest.TestCase):
    def people(self):
        users = [ul.User(acct(1), "a@x.com", "A", True, ["Eng", "Leaders"]),
                 ul.User(acct(2), "b@x.com", "B", True, ["Eng"]),
                 ul.User(acct(3), "c@x.com", "C", False, ["Eng"]),
                 ul.User(acct(4), "d@x.com", "D", True, [])]
        return ul.People(users)

    def test_person_beats_group_beats_everyone_and_highest_group_wins(self):
        rules = [ul.Rule("everyone", "", 200), ul.Rule("group", "eng", 1000),
                 ul.Rule("group", "Leaders", 3000), ul.Rule("person", "b@x.com", 50)]
        targets, used = ul.resolve_targets(rules, self.people())
        self.assertTrue(used)
        self.assertEqual(targets[acct(1)][0], 3000)   # highest of two groups
        self.assertEqual(targets[acct(2)][0], 50)     # person rule beats group even though lower
        self.assertEqual(targets[acct(4)][0], 200)    # only 'everyone'
        self.assertNotIn(acct(3), targets)            # inactive users are skipped

    def test_unlimited_is_highest_and_none_is_lowest_between_groups(self):
        rules = [ul.Rule("group", "Eng", 1000), ul.Rule("group", "Leaders", ul.UNLIMITED)]
        targets, _ = ul.resolve_targets(rules, self.people())
        self.assertEqual(targets[acct(1)][0], ul.UNLIMITED)
        rules = [ul.Rule("group", "Eng", 1000), ul.Rule("group", "Leaders", None)]
        targets, _ = ul.resolve_targets(rules, self.people())
        self.assertEqual(targets[acct(1)][0], 1000)     # 'none' never beats a real limit in the same tier

    def test_unlimited_becomes_the_organisation_allowance(self):
        targets = {"a": (ul.UNLIMITED, "r"), "b": (300, "r"), "c": (None, "r")}
        self.assertEqual(ul.resolve_unlimited(targets, 100000), {"a": (100000, "r"), "b": (300, "r"), "c": (None, "r")})
        with self.assertRaises(SystemExit):
            ul.resolve_unlimited(targets, None)

    def test_unknown_email_and_group_stop_the_run(self):
        for rule in (ul.Rule("person", "nobody@x.com", 100), ul.Rule("group", "Ghosts", 100)):
            with self.assertRaises(SystemExit) as cm:
                ul.resolve_targets([rule], self.people())
            self.assertIn("could not be worked out", str(cm.exception))

    def test_excel_damaged_account_id_is_caught(self):
        with self.assertRaises(SystemExit) as cm:
            ul.resolve_targets([ul.Rule("person", "5.01E+23", 100)], None)
        self.assertIn("Excel", str(cm.exception))

    def test_limit_text(self):
        self.assertEqual(ul.parse_limit_text("25"), 25)
        self.assertIsNone(ul.parse_limit_text("none"))
        self.assertEqual(ul.parse_limit_text("Unlimited"), ul.UNLIMITED)
        for bad in ("24", "1.5", "-5", "", "lots"):
            with self.assertRaises(ValueError):
                ul.parse_limit_text(bad)


class DecideTests(unittest.TestCase):
    def test_lowering_is_held_back_unless_allowed(self):
        targets = {"a": (100, "r"), "b": (100, "r"), "c": (100, "r"), "d": (None, "r")}
        states = {"a": {"limit": 500}, "b": {"limit": 100}, "c": {"limit": None}, "d": {"limit": 300}}
        rows = {r.account_id: r for r in ul.decide(targets, states)}
        self.assertEqual(rows["a"].status, "held back")
        self.assertEqual(rows["b"].status, "already correct")
        self.assertEqual(rows["c"].status, "will change")    # no limit -> a limit is not 'lowering'
        self.assertEqual(rows["d"].status, "will change")    # removal
        self.assertEqual(ul.decide({"a": (100, "r")}, {"a": {"limit": 500}}, allow_lowering=True)[0].status, "will change")

    def test_warns_when_new_limit_is_at_or_below_usage(self):
        row = ul.decide({"a": (100, "r")}, {"a": {"limit": None, "usage": 150}})[0]
        self.assertTrue(any("blocked" in w for w in row.warnings))


def upload_rows(path):
    """Reads an upload-format file the way the admin upload page would. Returns [(accountId, int or None)]."""
    raw = Path(path).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "must not start with a byte-order mark"
    lines = raw.decode("utf-8").splitlines()
    assert lines[0] == "accountId,limit", lines[0]
    return [(a, None if v == "delete" else int(v)) for a, v in (line.split(",") for line in lines[1:])]


class FileTests(unittest.TestCase):
    def test_upload_file_has_exact_header_no_bom_and_delete_word(self):
        with tempfile.TemporaryDirectory() as d:
            rows = [ul.Row(acct(1), 100, "r", None, 0, "will change", "", []),
                    ul.Row(acct(2), None, "r", 100, 0, "will change", "", [])]
            (path,) = ul.write_upload_files(rows, d)
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(raw.decode().splitlines(), ["accountId,limit", f"{acct(1)},100", f"{acct(2)},delete"])
            self.assertEqual(upload_rows(path), [(acct(1), 100), (acct(2), None)])

    def test_big_lists_are_split_under_the_size_limit(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ul, "MAX_FILE_BYTES", 400):
            rows = [ul.Row(acct(i), 100, "r", None, 0, "will change", "", []) for i in range(1, 40)]
            paths = ul.write_upload_files(rows, d)
            self.assertGreater(len(paths), 1)
            self.assertEqual(sum(len(upload_rows(p)) for p in paths), 39)



def run(argv, api, inputs=()):
    """Run a command against the fake API. Returns (exit code, printed text)."""
    out = io.StringIO()
    answers = iter(inputs)
    fake_client = lambda args: (make_client(api), ORG)
    with contextlib.redirect_stdout(out), mock.patch.object(ul, "make_client", fake_client), \
            mock.patch.object(ul, "ask", lambda prompt="": next(answers)), \
            mock.patch.object(time, "sleep", lambda s: None):
        try:
            code = ul.main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.out = ["--output-folder", self.dir.name]

    def users_file(self, n):
        p = Path(self.dir.name) / "users.csv"
        with open(p, "w", encoding="utf-8-sig", newline="") as f:
            f.write("User ID,Email,User name,User status,Groups\n")
            for i in range(1, n + 1):
                f.write(f"{acct(i)},u{i}@x.com,User {i},Active,{'Eng' if i % 2 else ''}\n")
        return p

    def latest(self, name="ui-set-limits.csv"):
        return sorted(Path(self.dir.name).glob(f"*/*/{name}"))[-1]

    def test_ui_file_then_api_set_then_rerun_reports_nothing_to_change(self):
        api = FakeApi(limits={acct(1): 5000, acct(2): 100}, usage={acct(3): 500})
        users = self.users_file(6)
        wanted = Path(self.dir.name) / "set-limits.csv"
        wanted.write_text("who,limit\ngroup:Eng,1000\nperson:u3@x.com,200\nperson:" + acct(6) + ",none\n")
        base = ["--org", "t", "--file", str(wanted), "--users-export", str(users)] + self.out
        code, text = run(["ui-set-limits"] + base, api)
        self.assertEqual(code, 0, text)
        self.assertEqual(api.limits[acct(1)], 5000)    # ui-set-limits sends nothing
        self.assertNotIn("PUT", [m for m, _ in api.calls])
        review = self.latest("review.csv").read_text(encoding="utf-8-sig")
        self.assertIn("held back", review)             # acct(1): 5000 -> 1000 would lower
        self.assertIn("blocked", review)               # acct(3): limit 200 below usage 500
        rows = dict(upload_rows(self.latest()))
        self.assertNotIn(acct(1), rows)                # held back
        self.assertNotIn(acct(2), rows)                # in no line, so never touched
        self.assertEqual(rows[acct(5)], 1000)

        code, text = run(["api-set-limits", "--dry-run"] + base, api)
        self.assertEqual(code, 0, text)
        self.assertIn("Dry run", text)
        self.assertEqual(api.limits.get(acct(3)), None)

        code, text = run(["api-set-limits"] + base, api, inputs=["y"])
        self.assertEqual(code, 0, text)
        self.assertEqual(api.limits[acct(3)], 200)
        self.assertEqual(api.limits[acct(5)], 1000)
        self.assertNotIn(acct(6), api.limits)
        self.assertEqual(api.limits[acct(1)], 5000)    # protected

        code, text = run(["api-set-limits", "--yes"] + base, api)
        self.assertEqual(code, 0)
        self.assertIn("Nothing to change", text)

    def test_api_set_limits_reports_rejected_rows_and_silent_non_changes(self):
        api = FakeApi()
        api.reject[acct(2)] = (404, "account-not-found")
        api.ignore_sets.add(acct(3))
        people = sum((["--person", acct(i)] for i in (1, 2, 3)), [])
        code, text = run(["api-set-limits", "--org", "t", "--limit", "100", "--yes"] + people + self.out, api)
        self.assertEqual(code, 1)
        attention = self.latest("needs-attention.csv").read_text(encoding="utf-8-sig")
        self.assertIn("account-not-found", attention)
        self.assertIn(acct(3), attention)              # service said success but limit did not stick
        self.assertNotIn(acct(1), attention)
    def test_scale_batches_and_confirmation(self):
        api = FakeApi()
        n = 1234
        users = self.users_file(n)
        args = ["api-set-limits", "--org", "t", "--everyone", "--limit", "100", "--users-export", str(users)] + self.out
        code, _ = run(args + ["--yes"], api, inputs=["no"])
        self.assertEqual(code, 2)                      # everyone / more than 500 needs the typed number, --yes is not enough
        self.assertEqual(api.limits, {})
        code, _ = run(args, api, inputs=[str(n)])
        self.assertEqual(code, 0)
        self.assertEqual(len(api.limits), n)
        self.assertEqual(sum(1 for m, p in api.calls if m == "PUT"), -(-n // 50))
    def test_removal_is_safe_to_repeat(self):
        api = FakeApi(limits={acct(1): 100})
        args = ["api-set-limits", "--org", "t", "--person", acct(1), "--person", acct(2), "--limit", "none"] + self.out
        # acct(2) has no limit already, so only one removal is needed: the typed count is 1.
        code, text = run(args, api, inputs=["1"])
        self.assertEqual(code, 0, text)
        self.assertIn("Already correct:  1", text)
        self.assertEqual(api.limits, {})
        code, text = run(args, api)
        self.assertIn("Nothing to change", text)
    def test_ui_set_limits_for_50000_people_is_quick_and_batched(self):
        n = 50000
        api = FakeApi()
        users = self.users_file(n)
        started = time.time()
        code, text = run(["ui-set-limits", "--org", "t", "--everyone", "--limit", "200", "--users-export", str(users)] + self.out, api)
        self.assertEqual(code, 0, text)
        self.assertEqual(sum(1 for m, p in api.calls if p.endswith("/usage/search")), n // 100)
        self.assertEqual(len(upload_rows(self.latest())), n)
        self.assertLess(time.time() - started, 60)
    def test_fill_in_missing_only_gives_limits_to_people_without_one(self):
        api = FakeApi(limits={acct(1): 5000, acct(2): 50})   # these two already have limits
        users = self.users_file(5)
        args = ["fill-in-missing", "--org", "t", "--everyone", "--limit", "200", "--users-export", str(users)] + self.out
        code, text = run(args, api)                          # no questions asked, even for 'everyone'
        self.assertEqual(code, 0, text)
        self.assertEqual(api.limits[acct(1)], 5000)          # untouched, even though higher
        self.assertEqual(api.limits[acct(2)], 50)            # untouched, even though lower
        self.assertEqual({api.limits[acct(i)] for i in (3, 4, 5)}, {200})
        code, text = run(args, api)                          # tomorrow's run
        self.assertEqual(code, 0)
        self.assertIn("Nothing to do", text)

    def test_fill_in_missing_stops_when_far_more_people_than_expected(self):
        api = FakeApi()
        users = self.users_file(30)
        code, text = run(["fill-in-missing", "--org", "t", "--everyone", "--limit", "200", "--max-people", "10",
                          "--users-export", str(users)] + self.out, api)
        self.assertEqual(code, 2)
        self.assertEqual(api.limits, {})
        self.assertIn("--max-people 30", text)


    def test_limit_range_matches_what_the_service_accepts(self):
        self.assertEqual(ul.parse_limit_text("25"), 25)
        self.assertEqual(ul.parse_limit_text("9223372036854775807"), 2**63 - 1)
        for bad in ("24", "9223372036854775808", "1.5", "abc", ""):
            with self.assertRaises(ValueError, msg=bad):
                ul.parse_limit_text(bad)


    def test_unlimited_is_set_as_the_allowance_and_protected_from_the_daily_job(self):
        api = FakeApi(limits={acct(2): 50})
        users = self.users_file(4)
        code, text = run(["api-set-limits", "--org", "t", "--person", "u1@x.com", "--limit", "unlimited",
                          "--users-export", str(users), "--yes"] + self.out, api)
        self.assertEqual(code, 0, text)
        self.assertIn("equal to the organisation's allowance, 100000", text)
        self.assertEqual(api.limits[acct(1)], 100000)    # the allowance in FakeApi
        code, text = run(["fill-in-missing", "--org", "t", "--everyone", "--limit", "200",
                          "--users-export", str(users)] + self.out, api)
        self.assertEqual(api.limits[acct(1)], 100000)    # explicit unlimited left alone
        self.assertEqual(api.limits[acct(2)], 50)        # existing limit left alone
        self.assertEqual({api.limits[acct(i)] for i in (3, 4)}, {200})
    def test_check_setup_still_reports_groups_when_the_meter_is_not_switched_on(self):
        members = [{"accountId": acct(i), "status": "active", "accountType": "atlassian"} for i in range(1, 4)]

        def transport(method, url, headers, data):
            path = url.split("/admin", 1)[1]
            out = lambda status, obj: (status, {}, json.dumps(obj).encode())
            if path == f"/v1/orgs/{ORG}":
                return out(200, {"data": {"attributes": {"name": "Other org"}}})
            if "/meters" in path:
                return out(404, {"message": "Request failed to match any route"})
            if path == f"/v2/orgs/{ORG}/directories":
                return out(200, {"data": [{"directoryId": "d-1", "name": "Other"}]})
            if path.endswith("/groups/search"):
                return out(200, {"data": [{"id": "g-1", "name": "Okta-Sales", "externalSynced": True},
                                          {"id": "g-2", "name": "Local-Team", "externalSynced": False}], "links": {}})
            if path.endswith("/users/search"):
                return out(200, {"data": members, "links": {}})
            raise AssertionError(path)
        with mock.patch.object(ul, "make_client", lambda args: (make_client(transport), ORG)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = ul.main(["check-setup", "--org", "t", "--group", "okta-sales"] + self.out)
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn("1 synced from an identity provider", text)
        self.assertIn("'Okta-Sales' (synced from an identity provider): 3 members", text)


    def test_templates_load_and_upload_format_files_work_as_set_limits_files(self):
        here = Path(ul.__file__).parent / "templates"
        wanted = ul.load_rules_file(here / "set-limits.csv")
        self.assertEqual([(r.kind, r.limit) for r in wanted],
                         [("everyone", 200), ("group", 1000), ("group", ul.UNLIMITED), ("person", 5000), ("person", None)])
        upload = ul.load_rules_file(here / "ui-set-limits.csv")   # accountId,limit
        self.assertEqual([(r.kind, r.limit) for r in upload], [("person", 200), ("person", 1000), ("person", None)])
        self.assertEqual(len(upload_rows(here / "ui-set-limits.csv")), 3)   # and it is exactly the admin upload format


class DirectoryLookupTests(unittest.TestCase):
    """Looking up groups and people straight from the directory (with paging)."""

    def make_directory(self):
        engineers = [{"accountId": acct(i), "accountType": "atlassian", "status": "active",
                      "email": f"p{i}@x.com", "name": f"P{i}"} for i in range(1, 251)]

        def transport(method, url, headers, data):
            path = url.split("/admin", 1)[1]
            body = json.loads(data) if data else {}
            out = lambda obj: (200, {}, json.dumps(obj).encode())
            if path.endswith("/groups/search"):
                return out({"data": [{"id": "g-1", "name": "Engineering", "externalSynced": False},
                                     {"id": "g-2", "name": "Engineering-Archive", "externalSynced": True}],
                            "links": {"next": None}})
            if path.endswith("/users/search"):
                self.assertLessEqual(body["limit"], 100)
                start = int(body.get("cursor") or 0)
                members = engineers if body.get("groupIds") == ["g-1"] else engineers[:3]
                page = members[start:start + body["limit"]]
                more = start + body["limit"] < len(members)
                return out({"data": page, "links": {"next": str(start + body["limit"]) if more else None}})
            raise AssertionError(path)
        return transport

    def test_group_members_are_read_across_pages_and_exact_name_matched(self):
        client = make_client(self.make_directory())
        people = ul.people_from_directory(client, ORG, "d-1", [ul.Rule("group", "engineering", 200)], say=lambda *_: None)
        targets, _ = ul.resolve_targets([ul.Rule("group", "engineering", 200)], people)
        self.assertEqual(len(targets), 250)

    def test_unknown_group_stops_with_plain_message(self):
        client = make_client(self.make_directory())
        with self.assertRaises(SystemExit) as ctx:
            ul.people_from_directory(client, ORG, "d-1", [ul.Rule("group", "Nope", 200)], say=lambda *_: None)
        self.assertIn("No group called 'Nope'", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
