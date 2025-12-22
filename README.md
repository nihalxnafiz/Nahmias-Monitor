Nahmias Product Monitor

This small Python monitor checks a product page on Nahmias and sends a Discord webhook when availability or sizes change.

Setup (macOS / zsh):

1. Create and activate a virtualenv

```bash
python3 -m venv .venv
source .venv/bin/activate
```

2. Install dependencies

```bash
pip install -r "requirements.txt"
```

3. Run the monitor

```bash
python "monitor.py" --url "<PRODUCT_URL>" --webhook "<DISCORD_WEBHOOK_URL>" --interval 30
```

Notes and next steps
- The HTML parsing is heuristic. If Nahmias loads stock via JavaScript, consider inspecting the network XHR and calling that API directly or using Playwright.
- Keep the polling interval reasonable (30s+). Add proxying and rotation if you need higher frequency.
- The monitor saves a `state.json` file next to `monitor.py` by default to avoid repeat alerts.
