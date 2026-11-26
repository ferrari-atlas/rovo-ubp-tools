# Add agent names to a Rovo credits usage report

## What it is

A small script that adds an **Agent Name** column to the Rovo credits usage CSV you export from Atlassian Administration.

## Why use it

The export identifies each agent only by an ID, such as `3f9c1e2a-...`, which makes it hard to see which agents are using the most credits. This script looks up the name of every agent and adds it next to the ID, so the report is readable.

## What you need

- The usage CSV export (it must have the `Agent` and `Site Name` columns).
- A service account with OAuth 2.0 credentials and the `read:agent:rovo` scope. Create it in Atlassian Administration > Directory > Service accounts > Create credentials.
- Python 3.9 or later. There is nothing else to install.

## How to run it

1. Put `add_agent_names.py` in the same folder as your CSV.
2. Open a terminal in that folder and run:
   ```
   python3 add_agent_names.py
   ```
   To use a specific file, add its name: `python3 add_agent_names.py usage.csv`.
3. The first time, it asks for the service account client ID and secret.
   - On a Mac it saves them to your login Keychain, so you are only asked once.
   - On other systems it asks every time, or you can set the `ROVO_CLIENT_ID` and `ROVO_CLIENT_SECRET` environment variables.
   - To clear saved credentials, run `python3 add_agent_names.py --reset-credentials`.

## What you get

A new file next to your original, named `<your file>_with_agent_names.csv`. It is the same report with an **Agent Name** column added after **Agent**. Your original file is not changed.

Some rows show a label instead of a name:

| Label | Meaning |
|---|---|
| Deactivated agent (name unavailable) | The agent has been deactivated, so its name can't be read. |
| Not found in API | No agent with that ID was found on that site. |
| Lookup error (re-run to retry) | A temporary problem. Run the script again. |
| Site lookup failed | The service account can't access that site. Check its access. |
