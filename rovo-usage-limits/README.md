# Rovo credit usage limits tool

This tool uses the Meters API to automate the workflow to **set, change and remove monthly Rovo credit limits**. It is for organisations that want to set per-user or per-group allocations through the API rather than one by one in the admin UI.
Current documentation for this feature:
https://developer.atlassian.com/cloud/admin/organization/rest/api-group-meters

## What you need

- **Organisation admin access** in Atlassian Administration.
- **An organisation API key without scopes.** This is not a personal API token. See "Your first 10 minutes" for how to create one. Keys expire after 7 days unless you choose a later date, and after one year at most.
- **The Rovo credits meter enabled for your organisation.** If it isn't available you'll see an error running the tool. 
- **Python 3.9 or later.** 

### Atlassian APIs used

| API | What the tool uses it for |
|---|---|
| [Meters API](https://developer.atlassian.com/cloud/admin/organization/rest/api-group-meters) | Find the Rovo credits meter, read limits and usage, set and remove limits, and read the organisation allowance |
| [Organizations REST API](https://developer.atlassian.com/cloud/admin/organization/rest/) | Look up the organisation, its directories, its users (by email, by status, or by group) and its groups |

### Where your key is kept

- **On a Mac,** the tool saves your organisation ID and API key in your login Keychain the first time you give them.
- **On any other system,** set two environment variables before you run the tool. The tool has been tested on a Mac only.

  macOS or Linux:
  ```
  export ROVO_ORG_ID="your-organisation-id"
  export ROVO_ORG_API_KEY="your-api-key"
  ```
  Windows PowerShell (use `python` in place of `python3` in the commands below):
  ```
  $env:ROVO_ORG_ID = "your-organisation-id"
  $env:ROVO_ORG_API_KEY = "your-api-key"
  ```
  The variables hold one organisation at a time. Without them, and off a Mac, the tool asks for the ID and key each time you run it.

## Getting Started

**1. Create an API key.** In Atlassian Administration choose Organization settings > API keys > Create API key > **API key without scopes**. Copy org ID and the API key from the confirmation screen. You can also find your organisation ID in the Atlassian Administration web address after `/o/`.

**2. Check the connection.** The `--org` name is a short name you choose for this organisation, such as the customer's name. The tool uses it to find the saved key, so use a different name for each organisation you work with.
```
python3 usage_limits.py check-setup --org acme
```
The first time, it asks for the organisation ID and the key (the key stays hidden). It then shows the organisation name, whether the credits meter is available, the organisation allowance, and your groups. It changes nothing.

**3. Test applying a limit to a single user.**

```
python3 usage_limits.py api-set-limits --org acme --person jane@acme.com --limit 300 --dry-run
python3 usage_limits.py api-set-limits --org acme --person jane@acme.com --limit 300
python3 usage_limits.py show-limits    --org acme --person jane@acme.com
python3 usage_limits.py api-set-limits --org acme --person jane@acme.com --limit none
```
The first command shows what would happen and changes nothing (`--dry-run`). The second sets the limit after asking you to confirm. The third shows the limit and the usage. The last removes the limit again.

## Available workflows

Every command that makes changes works in the same way. It works out the changes, shows you a summary, and writes a `review.csv` you can read. Then it either asks you to confirm (`api-set-limits`) or writes a file for you to upload (`ui-set-limits`). Add `--dry-run` to `api-set-limits` to look without changing anything.

### Give everyone a default limit
```
python3 usage_limits.py api-set-limits --org acme --everyone --limit 200
```
"Everyone" means every active user. Because this covers the whole organisation, the tool asks you to type the number of users before it goes ahead.

### Give the users in a group a different limit
```
python3 usage_limits.py api-set-limits --org acme --group Engineering --limit 1000
```
Use the group's name or its ID. If two groups have the same name, the tool stops and asks for the ID.

A group limit is a snapshot. The tool sets the limit for each user who is in the group at the moment you run it. Users who join the group later aren't covered until you run it again.

### Set a limit for one user or a list of users
```
python3 usage_limits.py api-set-limits --org acme --person jane@acme.com --limit 5000
python3 usage_limits.py api-set-limits --org acme --person jane@acme.com --person raj@acme.com --limit 5000
```
Use an email address or an Atlassian account ID. For a longer list, put the users in a set-limits file (see below).

### Remove limits
Use `--limit none` with any of the choices above: one user, a list, the users in a group, or everyone.
```
python3 usage_limits.py api-set-limits --org acme --group Contractors --limit none
```
A user with no limit is limited only by the organisation's allowance. The tool asks you to type the number of users before it removes limits.

### Make a user explicitly unlimited
```
python3 usage_limits.py api-set-limits --org acme --person ceo@acme.com --limit unlimited
```
`unlimited` sets the user's limit to the organisation's allowance, as a plain number. The summary tells you what that number is. If the allowance changes later, run the command again.

`none` and `unlimited` are different. `none` removes a limit, which is the normal state for a user without one. `unlimited` is an explicit decision you make for a particular user.

### Set the limit on newly added users
```
python3 usage_limits.py fill-in-missing --org acme --everyone --limit 200
```
This gives the limit only to users who have none, such as new joiners. It never changes anyone who already has a limit, including anyone you made unlimited, so it is safe to run again and again. It asks no questions.

The command does not run itself. It is built so that you can schedule it with your usual scheduler, such as cron or Task Scheduler, to cover new joiners every day. A scheduling guide is not included yet. If you schedule it, use the environment variables above.

As a safety measure it does nothing if more than 100 users need a limit, and tells you how to allow more. That protects you from a mistake, for example a wrong group name. For a first run on a large organisation, add `--max-people` with the number it suggests.

### Show limits
```
python3 usage_limits.py show-limits --org acme --person jane@acme.com
python3 usage_limits.py show-limits --org acme --group Engineering
python3 usage_limits.py show-limits --org acme --everyone
```
This shows each user's limit, how much they have used, how much is left, and their account status. It changes nothing.

## Implementing a lifecycle for limits

Most customers start with one limit for everyone, then adjust by group, then handle exceptions. Doing that with a set-limits file means you review it once and keep it as your record.

**1. Write the set-limits file.** Copy `templates/set-limits.csv` to `acme-limits.csv` and edit it:
```
who,limit
everyone,200
group:Engineering,1000
group:Support,1500
group:Leadership,unlimited
person:jane@acme.com,5000
person:contractor@acme.com,none
```

**2. Look first.**
```
python3 usage_limits.py api-set-limits --org acme --file acme-limits.csv --dry-run
```
Read the summary and `review.csv`.

**3. Set the limits.**
```
python3 usage_limits.py api-set-limits --org acme --file acme-limits.csv
```

**4. Cover new joiners as a scheduled job.**
```
python3 usage_limits.py fill-in-missing --org acme --file acme-limits.csv
```
New users get the right limit for their group.

**5. Run step 3 again** whenever you change the file, or after group membership changes. Only what has changed is touched.

### How conflicts are handled

A user can match more than one line. The most specific line wins:

1. A line that names the user takes precedent over everything else.
2. Otherwise, a group line takes precedent over `everyone`.
3. If the user is in two groups, the higher limit takes precedent. `unlimited` counts as the highest, and `none` as the lowest.
4. Users no line covers are never touched.

With the file above:

| User | Matches | Gets |
|---|---|---|
| Jane, in Engineering | her own line, Engineering, everyone | 5000 (her own line) |
| Sam, in Engineering | Engineering, everyone | 1000 |
| Priya, in Engineering and Support | both groups, everyone | 1500 (higher of the two groups) |
| Alex, in no group | everyone | 200 |

### The set-limits file

- The first row is `who,limit`.
- `who` is `everyone`, `group:NAME`, or `person:EMAIL-OR-ACCOUNT-ID`. A bare email or account ID also works.
- `limit` is a whole number of 25 or more, `unlimited`, or `none`.
- Lines that start with `#` are ignored, so you can leave notes in the file.
- A file in the Atlassian bulk upload format (`accountId,limit`, with `delete` to remove a limit) also works as a set-limits file.

## Upload it yourself, or set the limits straight away

Both ways use the same choices and the same checks.

| | `ui-set-limits` | `api-set-limits` |
|---|---|---|
| What it does | Writes `ui-set-limits.csv`. You upload it in Atlassian Administration > Usage > Meters > Rovo credits > Set usage limits. | Sets the limits for you. |
| Sends anything to Atlassian | No | Yes, after you confirm |
| How long it takes | The upload can take a few hours. You get an email when it's done. | Minutes, even for tens of thousands of users |
| You see | Atlassian's own results file | A result for every user, and `needs-attention.csv` for any that failed |
| Needs | The bulk upload page, which is being rolled out | An API key |

```
python3 usage_limits.py ui-set-limits  --org acme --file acme-limits.csv
python3 usage_limits.py api-set-limits --org acme --file acme-limits.csv
```

Don't open the upload file in Excel and save it. Excel can damage the account IDs. To change something, change your choices and run the command again.

## What the tool won't do without asking

- **It never lowers a limit** unless you add `--allow-lowering`. A change that would lower someone's limit is held back and listed in `review.csv`. This keeps any raises you approved individually.
- **It asks before it changes anything** when you use `api-set-limits`. For larger changes it asks you to type the number of users: removals, `everyone`, and any change to more than 500 users.
- **It never touches a user that nothing you asked for covers.**
- **It warns you** when a new limit is at or below a user's current usage, which blocks them straight away, and when a limit is above the organisation's allowance.

## Good to know

- **Suspended users** keep any limit they had, can have a limit set, and are left out of `everyone`. Their limit is still there after they are reactivated.
- **Removed users** can't be looked up by email while they are removed. If they are added back, they keep the same account and the same limit.
- **`everyone` includes bot and service accounts** that are active, the same as the active user count in Atlassian Administration. Use a `person:` line to give one of them a different limit.
- **Limits are whole numbers from 25** up to 9,223,372,036,854,775,807. Limits can be higher than the organisation's allowance. The tool warns you when they are.
- **A limit stays from one month to the next.** Usage resets on the reset date. The limit doesn't.
- **Every run is safe to repeat.** The tool reads the current limits first and skips anything already correct. If a run stops halfway, run the same command again.
- **Slow-down messages are normal on big runs.** The tool waits and carries on by itself. Use `--requests-per-second` to go slower.

## If something goes wrong

| What you see | What it means and what to do |
|---|---|
| The API key was not accepted | The key is wrong, expired, or is a personal API token. Create an organisation API key without scopes and run `check-setup` again. To clear a saved key, run `forget-keys --org NAME`. |
| "Request failed to match any route", or a message that the credits meter is not available | The Meters API isn't enabled for your organisation. Ask your Atlassian contact to enable it. |
| "No group called ..." | The name doesn't match. Check the spelling, or use the group's ID. `check-setup --group NAME` shows what the tool can see. |
| "No one with the email ..." | The user isn't in the directory. They may have been removed, or not accepted their invitation. |
| "Would be blocked straight away" | The new limit is at or below what the user has already used this month. They can't use Rovo credits until the limit is raised or the month resets. |
| Held back | The change would lower a limit. Add `--allow-lowering` if that is what you want. |
| "Need attention" and a `needs-attention.csv` file | The file lists each user that failed and why. Fix the cause and run the same command again. It retries only what is still wrong. |
| "Stopped without changing anything" from `fill-in-missing` | More users need a limit than the safety limit allows. Check your choices. If the number is right, add the `--max-people` value it suggests. |

## Not tested yet

- The bulk upload in Atlassian Administration, which was not available when this was written.
- Groups of more than 100 users, and runs of more than 500 users, against a live organisation. The tool has been tested with simulated data up to 50,000 users.
- Any system other than macOS.

## Reference

Every command takes `--org NAME`. Run `python3 usage_limits.py COMMAND --help` for all the options.

| Command | What it does |
|---|---|
| `check-setup` | Tests the connection and shows the organisation, the credits meter, the allowance and your groups. Changes nothing. |
| `show-limits` | Shows limits and usage for chosen users. Changes nothing. |
| `ui-set-limits` | Works out the changes and writes a file to upload. Sends nothing. |
| `api-set-limits` | Works out the changes, shows them, asks, then sets the limits. |
| `fill-in-missing` | Gives a limit to users who have none. Safe to schedule. |
| `forget-keys` | Removes the saved organisation ID and key from the Keychain. |

**Where files go.** Each run writes to `output/NAME/DATE-TIME/`:
- `review.csv` has one row per user with the current and new limit, the reason, and any warnings.
- `ui-set-limits.csv` is the file to upload, when there is something to change.
- `needs-attention.csv` lists any failures.

`output/NAME/run-log.txt` records every command and everything it printed. These files contain email addresses and account IDs, so keep them private.
