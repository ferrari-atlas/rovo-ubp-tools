# Spec: Rovo credit limits tool

A starting point for building your own tool to manage monthly Rovo credit limits with an AI coding agent.

Current documentation for the feature:
https://developer.atlassian.com/cloud/admin/organization/rest/api-group-meters

## How to use this document

This spec describes **what the tool should do and what to watch out for**. It deliberately does not say how to build it. Choose the language, structure, storage and scheduling that fit your environment. Section 9 lists the choices that are yours to make.

Suggested way to work:
1. Give this document to your coding agent and ask it to propose a plan and ask you about the choices in section 9 before it writes code.
2. Build in the order in section 10, checking each step against a test organisation before moving on.
3. Use the scenarios in section 8 as your acceptance checks.

---

## 1. Purpose

Let an organisation admin **set, change and remove monthly Rovo credit limits** for users, whether that is all active users or a list of named users, without clicking through each user.

Atlassian stores a limit per user. Limits by group are not supported today, so the tool does not offer them. The tool's job is to turn "all active users" or "these people" into a list of users, work out what needs to change, show the admin, and apply it. The intent is that every active user has a limit: a default for all active users, exceptions for named users, and a job that covers new joiners.

## 2. Who uses it and where it runs

- An organisation admin with access to Atlassian Administration. Not necessarily a programmer.
- Run by hand for setup and changes, and optionally on a schedule to cover new joiners.
- Everything the admin needs to read must be in plain English. Name things after what the admin is trying to do, not after how the tool works.

## 3. What it uses

| Need | Source |
|---|---|
| Find the Rovo credits meter, read limits and usage, set and remove limits, read the organisation allowance | Meters API (must be enabled for the organisation) |
| Find the organisation, its directories, its users (by email or status) | Organizations REST API |

- One **organisation API key without scopes** covers both. It is not a personal API token. Keys expire (7 days by default, one year at most), so expect them to be renewed.
- The tool does not need the user provisioning (SCIM) API.
- Base address: `https://api.atlassian.com/admin`. Authentication: `Authorization: Bearer <API key>`.
- Avoid the deprecated v1 user endpoints and the v2 `GET` list endpoint for users.

## 4. Capabilities

Describe each as a job the admin wants done.

### 4.1 Check the setup (read-only)
Confirm the key works and show: the organisation name, whether the credits meter is available and supports limits, the organisation allowance, and the directories. Give a plain explanation for each failure (key rejected, key for a different organisation, Meters API not enabled, meter not found).

### 4.2 Choose who and what limit
Two ways to say who, plus a limit:
- **All active users**: every active user, as they are at the time of the run.
- **People**: named users (by email or account ID).
- **Limit**: a whole number, or `none` (remove the limit).

Admins must also be able to give many choices at once in one file with two columns, `who` and `limit`. `who` is `all-active-users` or `person:EMAIL-OR-ID`. Lines starting with `#` are comments. Accepting the Atlassian bulk-upload format (`accountId,limit`, with `delete` to remove) as input is a nice extra.

### 4.3 Work out the changes and show them
Before anything changes:
1. Turn the choices into a list of users and the limit each should get.
2. Read each user's current limit and usage.
3. Decide for each user: will change, already correct, or held back.
4. Show a short summary and write a review file the admin can read (one row per user: current limit, new limit, reason, warnings).

### 4.4 Apply the changes
Two routes sharing the same choices and the same checks. Offer whichever your environment allows.
- **Produce a file for the admin to upload** in Atlassian Administration (Usage > Meters > Rovo credits > Set usage limits). Sends nothing.
- **Set the limits through the API** after the admin confirms. Include a dry-run that shows what would happen and changes nothing.

### 4.5 Show who has what (read-only)
For chosen users: limit, usage, remaining, account status.

### 4.6 Cover new joiners
Give a limit only to users who have none. Never change anyone who already has a limit. Safe to repeat, and safe to run unattended on a schedule. It must stop and change nothing if more users need a limit than a safety number (suggest 100), and say how to allow more. That protects against a mistake such as a wrong file.

## 5. Rules the tool must follow

**Which choice wins when a user matches several.**
1. A named user beats `all-active-users`.
2. If two choices of the same kind give one user different limits, stop and change nothing, and say who. Do not pick one.
3. Users no choice covers are never touched.

**Meaning of the limit values.**
- `none` removes the limit. This is the normal state for a user without one.
- There is no "unlimited" value. A user who needs more than the default gets a named-user choice with a higher number, and the new-joiner job never overrides a number someone already has.
- Numbers are whole numbers from 25 up to 9,223,372,036,854,775,807 (the service accepts a 64-bit integer; the maximum was found by testing). A limit may be above the organisation allowance; warn but allow.

**Safety.**
- Never lower an existing limit unless the admin explicitly asks. Hold the change back and list it in the review file.
- Ask for confirmation before applying through the API. For bigger changes (removals, `all-active-users`, more than about 500 users) ask the admin to type the number of users.
- Warn when a new limit is at or below the user's current usage, because that blocks them straight away.
- Skip anything already correct, so every run is safe to repeat and a half-finished run can be re-run.
- Stop with a clear message, changing nothing, if any part of the request could not be resolved (unknown email, duplicate emails, conflicting choices).
- Check after applying: read the limits back and report any that do not match. Changes can take a few seconds to appear, so allow a short retry.
- Keep a record of what was run and what was printed, so results can be reviewed later. This record holds emails and account IDs and must be treated as private.

## 6. Behaviours of the services that are easy to get wrong

These were found by building and testing against a live organisation.

**Finding the meter.** `GET /v1/orgs/{orgId}/meters?key=rovo-credits`. If this returns 404 "Request failed to match any route", the key is fine and the Meters API is not enabled for the organisation. Say so plainly rather than "not found". Check that the meter reports that it supports limits.

**Reading limits and usage.** `POST /v1/orgs/{orgId}/meters/{meterId}/usage/search` with `{"filters": {"accountIds": [...]}}`, up to 100 IDs per request. The results come back in the same order as the IDs sent; check the count matches and stop if it does not.

**Setting limits.** `PUT /v1/orgs/{orgId}/meters/{meterId}/limits` with `{"rows": [{"accountId": "...", "limit": 300}]}`, up to 50 rows per request. The response can be 200 or 207 (partial success) with a result per user, so check each user, not just the status code.

**Removing a limit.** `DELETE /v1/orgs/{orgId}/meters/{meterId}/limits/{accountId}`, one user per call. A 404 "limit-not-found" means there was no limit, which is the outcome you wanted, so treat it as success.

**Organisation allowance.** `GET /v1/orgs/{orgId}/meters/{meterId}/summary`.

**Directories.** `GET /v2/orgs/{orgId}/directories`. If there is more than one, the admin must choose.

**Users.** A search posted to `/v2/orgs/{orgId}/directories/{directoryId}/users/search`. It returns pages of up to 100 and a `links.next` cursor; send it back as `cursor` until it is absent. Users can be filtered by `status` and by `emails` (batch these, about 100 at a time).

**Slowing down.** The services answer 429 when asked too fast, and sometimes 5xx. Wait for the time given in the `X-Retry-After` (or `Retry-After`) header, otherwise back off, then retry a limited number of times. Pace requests (about 3 per second worked). Because every write sets an absolute value, retrying is always safe.

**Who counts as "all active users".** Active users, matching the active user count shown in Atlassian Administration. This includes active bot and service accounts; a named-user choice can override one.

**Account statuses.** Suspended users keep their limit, can have one set, and are left out of "all active users". Removed users cannot be looked up by email, and if they are added back they keep the same account and limit. Invited users appear as active.

**Upload file format.** Two columns, header exactly `accountId,limit`, limit being a number or `delete`. Write plain UTF-8 with no byte-order mark, since the upload page rejects a header that does not match exactly. Keep each file under about 9 MiB (the page allows 10) and split into numbered files if needed. Warn the admin not to open and save the file in Excel, which can turn account IDs into numbers such as `5.01E+23`; also reject such IDs when read from a file.

## 7. Output

Per run, in a folder named for the organisation and the time:
- the review file (one row per user, current and new limit, reason, warnings)
- the upload file, when there is something to change and the upload route was chosen
- a list of users that need attention, with the reason for each, when any failed
- a running log of every command and everything it printed

Tell the admin at the end what happened in plain numbers: how many changed, were already correct, were held back, or failed. A re-run should retry only what is still wrong.

## 8. Acceptance scenarios

Test on a non-production organisation, or use dry-run first.

1. Setup check succeeds with a valid key, and gives a clear message for a bad key, a key for another organisation, and an organisation without the Meters API.
2. Set a limit for one user, read it back, then remove it.
3. Set a limit for all active users, and confirm the count matches the active user count in Atlassian Administration. Confirm the admin is asked to type the number.
4. Use a file with `all-active-users` and a named user. Confirm the named user gets their own number and everyone else gets the `all-active-users` number. Give one user two different numbers in the same file and confirm the run stops.
5. Lowering a limit is held back unless explicitly allowed.
6. The new-joiner job leaves a user with an exception number alone.
7. The new-joiner job gives a limit only to users with none, does nothing when all have one, and stops without changing anything when more users need one than the safety number.
8. A limit at or below current usage produces a warning.
9. A repeat run changes nothing. A run stopped halfway, then re-run, finishes correctly.
10. A limit below 25, a non-number, a group line, and an unknown email are each rejected before anything changes.
11. Dry-run changes nothing.

## 9. Choices for you

Decide these to fit your environment. The spec works with any of them.

- **Language and runtime.** Whatever you can run and support. The original used a single script with no dependencies.
- **How it is run.** Command line, a scheduled job, a notebook, an internal web page, or part of an existing automation platform.
- **Where the API key lives.** An operating system keychain, a secrets manager, or environment variables. Never in a file next to the tool, and never printed.
- **Scheduling the new-joiner job.** cron, Task Scheduler, a pipeline, or your automation platform. It needs the key available without a person present.
- **Which apply route to offer.** API only, upload file only, or both.
- **Who approves.** Interactive confirmation at the prompt, or a review-file approval step in your change process.
- **Where results go.** Local folder, shared drive, ticket attachment. The files contain emails and account IDs.
- **User source.** Read directly from the directory (as above), or from an exported users file if the API is not available to you.
- **Scale.** The original was tested with simulated data up to 50,000 users, and with a live organisation on small runs. Check your own size.

## 10. Suggested build order

1. Connection and setup check (4.1).
2. Read limits and usage for a few named users (4.5).
3. Set and remove for a named user, with read-back verification (4.4, API route).
4. All active users, including paging.
5. Choice file and the winning rules (4.2, section 5).
6. Review file, dry-run, confirmations and warnings (4.3).
7. New-joiner job (4.6).
8. Upload-file route.
9. Scheduling.

## 11. Not yet verified

- Upload files large enough to need splitting (over about 9 MiB) in Atlassian Administration, and how long an upload takes for thousands of users. Small uploads that set a limit, remove one and set one below current usage were tested and work. An upload of 45 users finished almost at once.
- Runs over 500 users against a live organisation (tested with simulated data only).
- Operating systems other than macOS.

## 12. Out of scope

- Setting the organisation's overall allowance.
- Creating or changing users.
- Limits for anything other than the Rovo credits meter.
- Changing limits based on usage during the month.
