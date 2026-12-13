# ApplyTrack

ApplyTrack helps job seekers keep track of applications without copying every recruiting email into a spreadsheet. It shows each application's current stage, upcoming interviews and follow-up tasks. You can check the source email behind a change, review uncertain matches and export the tracker to Excel.

The agent uses DeepSeek to choose tools and look up earlier messages when needed. Python checks the evidence and verifies changes in a local SQLite database.

## Quick start

Use Python 3.11 or later. Run these commands from the repository root.

```sh
python -m venv .venv
```

Activate the environment with `.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS and Linux.

```sh
python -m pip install -e .
python -m streamlit run app.py
```

Select **Sample walkthrough** and click **Load sample walkthrough**. This mode uses scripted tool calls and fictional emails in a separate database. It works without credentials.

## Run the agent

Copy `.env.example` to `.env` and set `MODEL_API_KEY` to your DeepSeek key. In an activated terminal, run the agent on the included synthetic inbox.

```sh
applytrack import data/synthetic/live_demo_mailbox.json
applytrack process --limit 8
applytrack list
```

Open **My mailbox** and select **Run trace** to inspect the model's tool calls and results. Live processing sends message content and relevant history to the configured model and may incur API charges.

## Optional mailbox sync

For Gmail, set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` to your address and a Google app password. Run `applytrack gmail-check`. For Outlook, set `MAIL_PROVIDER=outlook`, configure a Microsoft desktop app with delegated `Mail.Read` and a localhost redirect, then run `applytrack outlook-login` with its client ID in `MS_CLIENT_ID`.

Use **My mailbox** to sync on demand, inspect imported mail and click **Run live agent**. The connectors read mail without sending replies or booking meetings. Keep `.env` and `runtime/` private.
