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

Playwright support

If Nahmias pages load stock via JavaScript, you can enable Playwright rendering by installing Playwright and running with --use-playwright.

Setup after creating your venv:

```bash
pip install -r requirements.txt
python -m playwright install
```

Run the monitor with Playwright enabled:

```bash
python monitor.py --url "<PRODUCT_URL>" --webhook "<DISCORD_WEBHOOK_URL>" --use-playwright
```

CI

A GitHub Actions workflow is included at `.github/workflows/ci.yml` that installs dependencies, downloads Playwright browsers, and runs the test suite on push.

Notes and next steps
- The HTML parsing is heuristic. If Nahmias loads stock via JavaScript, consider inspecting the network XHR and calling that API directly or using Playwright.
- Keep the polling interval reasonable (30s+). Add proxying and rotation if you need higher frequency.
- The monitor saves a `state.json` file next to `monitor.py` by default to avoid repeat alerts.
