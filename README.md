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

In **Agent demo**, click **Process next email** five times. Two applications appear, one interview is booked and moved, and the last invitation goes to **Needs review**. Open **Run trace** after the third email to see a rejected update, a thread lookup and a verified retry. **Schedule** exports confirmed upcoming appointments as an ICS snapshot.

This isolated demo replays recorded DeepSeek decisions on fictional emails. Tools, validation and database writes execute locally without credentials.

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

For continuous Gmail sync, run `applytrack watch --interval 300 --limit 20` in a terminal. This processes mail with the live model. Add `--sync-only` to import without model calls. Use `applytrack watch-status` to check progress and Ctrl+C to stop.

## Verify results

Run offline tests and summarize the saved comparison from the repository root.

```sh
python -m pip install -e ".[dev]"
python -m pytest -q
python -m applytrack.evaluate --summarize results/heldout.jsonl
```

The benchmark at `f309ce3` compares one decision with a tracker snapshot against a loop with thread retrieval and retries. Each policy ran three times on 30 held-out synthetic cases. The separate `results/correction.jsonl` retests one known offer correction after a rule change.

To run a new paid comparison with your configured model, use a fresh output path. Results may vary.

```sh
python -m applytrack.evaluate --split heldout --mode both --repeats 3 --workers 8 --out runtime/new.jsonl
```
