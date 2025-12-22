import json
import time
import random
from dataclasses import dataclass
from typing import Dict, Any, Optional

import requests
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

@dataclass
class StockSnapshot:
    title: str
    url: str
    in_stock: bool
    sizes: Dict[str, int]  # size -> quantity (0 if unknown)

def load_state(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return None

def save_state(path: str, data: Dict[str, Any]) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)

def fetch_html(url: str) -> str:
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    r.raise_for_status()
    return r.text

def parse_stock_from_html(url: str, html: str) -> StockSnapshot:
    """
    Replace this with the real parsing logic once you inspect the page.
    Common places:
    - <script type="application/ld+json">
    - embedded initial state JSON
    - variant options marked disabled/sold out
    """
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.text.strip() if soup.title else "Product")

    # Placeholder logic: look for common "sold out" text
    text = soup.get_text(" ", strip=True).lower()
    sold_out = "sold out" in text or "out of stock" in text

    return StockSnapshot(
        title=title,
        url=url,
        in_stock=not sold_out,
        sizes={}  # fill once you can extract variants/sizes
    )

def discord_webhook(webhook_url: str, snapshot: StockSnapshot, changed_fields: str) -> None:
    sizes_lines = []
    for size, qty in snapshot.sizes.items():
        if qty > 0:
            sizes_lines.append(f"**{size}**: {qty}")
    sizes_str = "\n".join(sizes_lines) if sizes_lines else "_(sizes unknown or not parsed yet)_"

    payload = {
        "content": None,
        "embeds": [{
            "title": snapshot.title,
            "url": snapshot.url,
            "description": f"**Status:** {'IN STOCK ✅' if snapshot.in_stock else 'OUT OF STOCK ❌'}\n\n"
                           f"**Sizes:**\n{sizes_str}\n\n"
                           f"**Change:** {changed_fields}",
        }]
    }
    r = requests.post(webhook_url, json=payload, timeout=20)
    r.raise_for_status()

def snapshot_to_dict(s: StockSnapshot) -> Dict[str, Any]:
    return {"title": s.title, "url": s.url, "in_stock": s.in_stock, "sizes": s.sizes}

def diff(prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> Optional[str]:
    if prev is None:
        return "First snapshot"
    if prev.get("in_stock") != curr.get("in_stock"):
        return f"in_stock: {prev.get('in_stock')} -> {curr.get('in_stock')}"
    if prev.get("sizes") != curr.get("sizes"):
        return "sizes changed"
    return None

def main():
    product_url = "PASTE_NAHMIAS_PRODUCT_URL_HERE"
    webhook_url = "PASTE_DISCORD_WEBHOOK_URL_HERE"
    state_path = "state.json"

    while True:
        try:
            html = fetch_html(product_url)
            snap = parse_stock_from_html(product_url, html)

            curr = snapshot_to_dict(snap)
            prev = load_state(state_path)

            change = diff(prev, curr)
            if change:
                discord_webhook(webhook_url, snap, change)
                save_state(state_path, curr)

        except Exception as e:
            # Optional: send errors to a separate webhook or log file
            print(f"[error] {e}")

        # Be respectful: add jitter so you don't hit the site on a perfect interval
        sleep_s = 25 + random.randint(0, 10)
        time.sleep(sleep_s)

if __name__ == "__main__":
    main()
