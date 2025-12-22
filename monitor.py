import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Dict, Any, Optional

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
)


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


def requests_session_with_retries(retries: int = 3, backoff: float = 0.5) -> requests.Session:
    session = requests.Session()
    retries_cfg = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]),
    )
    adapter = HTTPAdapter(max_retries=retries_cfg)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def fetch_html(url: str, timeout: int = 20) -> str:
    session = requests_session_with_retries()
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    r = session.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.text


def try_parse_json_ld(soup: BeautifulSoup) -> Optional[Dict[str, Any]]:
    # Parse <script type="application/ld+json"> blocks for structured product data
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "{}")
            if isinstance(data, list):
                for item in data:
                    if item.get("@type") in ("Product", "Offer"):
                        return item
            elif isinstance(data, dict) and data.get("@type") in ("Product", "Offer"):
                return data
        except Exception:
            continue
    return None


def parse_sizes_from_html(soup: BeautifulSoup) -> Dict[str, int]:
    sizes: Dict[str, int] = {}

    # 1) Look for <select> size options
    sel = soup.find("select")
    if sel:
        for opt in sel.find_all("option"):
            text = opt.get_text(strip=True)
            if not text:
                continue
            disabled = opt.has_attr("disabled") or "sold out" in text.lower()
            sizes[text] = 0 if not disabled else 0
        if sizes:
            return sizes

    # 2) Look for buttons or labels that may represent sizes
    candidates = soup.select("button, .size, .size-option, [data-size]")
    for el in candidates:
        text = el.get_text(strip=True)
        if not text or len(text) > 10:
            continue
        disabled = (
            el.has_attr("disabled")
            or "sold out" in el.get_text(" ", strip=True).lower()
            or "out of stock" in el.get_text(" ", strip=True).lower()
            or "sold-out" in " ".join(el.get("class", [])).lower()
        )
        sizes[text] = 0 if not disabled else 0

    # 3) Fallback: try common size keywords in page text and mark available
    if not sizes:
        text = soup.get_text(" ", strip=True)
        for candidate in ("XS", "S", "M", "L", "XL", "XXL", "US 6", "US 7"):
            if candidate in text:
                sizes[candidate] = 0

    return sizes


def parse_stock_from_html(url: str, html: str) -> StockSnapshot:
    soup = BeautifulSoup(html, "html.parser")

    title = (soup.title.text.strip() if soup.title else "Product")

    # Try JSON-LD first for canonical availability
    json_ld = try_parse_json_ld(soup)
    if json_ld:
        # common fields: offers -> availability
        offers = json_ld.get("offers") or json_ld
        availability = None
        if isinstance(offers, dict):
            availability = offers.get("availability")
        elif isinstance(offers, list) and offers:
            availability = offers[0].get("availability")

        in_stock = True
        if availability:
            availability_lower = str(availability).lower()
            if "outofstock" in availability_lower or "unavailable" in availability_lower:
                in_stock = False
            else:
                in_stock = True

        sizes = {}
        # Some JSON-LD includes variants
        try:
            variants = json_ld.get("hasVariant") or json_ld.get("variants")
            if isinstance(variants, list):
                for v in variants:
                    name = v.get("name") or v.get("sku") or v.get("size")
                    avail = v.get("availability")
                    if name:
                        qty = 0 if (not avail or "instock" in str(avail).lower()) else 0
                        sizes[str(name)] = qty
        except Exception:
            pass

        # If no sizes parsed, fallback to HTML parsing
        if not sizes:
            sizes = parse_sizes_from_html(soup)

        return StockSnapshot(title=title, url=url, in_stock=in_stock, sizes=sizes)

    # Fallback HTML heuristics
    text = soup.get_text(" ", strip=True).lower()
    sold_out = "sold out" in text or "out of stock" in text or "sold-out" in text
    sizes = parse_sizes_from_html(soup)

    return StockSnapshot(title=title, url=url, in_stock=not sold_out, sizes=sizes)


def snapshot_to_dict(s: StockSnapshot) -> Dict[str, Any]:
    return {"title": s.title, "url": s.url, "in_stock": s.in_stock, "sizes": s.sizes}


def diff(prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> Optional[str]:
    if prev is None:
        return "First snapshot"
    if prev.get("in_stock") != curr.get("in_stock"):
        return f"in_stock: {prev.get('in_stock')} -> {curr.get('in_stock')}"
    if prev.get("sizes") != curr.get("sizes"):
        # produce a small human readable summary of size diffs
        prev_sizes = prev.get("sizes", {})
        curr_sizes = curr.get("sizes", {})
        added = [s for s in curr_sizes.keys() if s not in prev_sizes]
        removed = [s for s in prev_sizes.keys() if s not in curr_sizes]
        changed = [s for s in curr_sizes.keys() if s in prev_sizes and curr_sizes[s] != prev_sizes[s]]
        parts = []
        if added:
            parts.append(f"sizes added: {', '.join(added)}")
        if removed:
            parts.append(f"sizes removed: {', '.join(removed)}")
        if changed:
            parts.append(f"sizes changed: {', '.join(changed)}")
        return "; ".join(parts) if parts else "sizes changed"
    return None


def send_discord_webhook(webhook_url: str, snapshot: StockSnapshot, change: str) -> None:
    sizes_lines = []
    for size, qty in snapshot.sizes.items():
        if qty > 0:
            sizes_lines.append(f"**{size}**: {qty}")
        else:
            sizes_lines.append(f"**{size}**: _unknown_")
    sizes_str = "\n".join(sizes_lines) if sizes_lines else "_(sizes unknown or not parsed yet)_"

    payload = {
        "content": None,
        "embeds": [
            {
                "title": snapshot.title,
                "url": snapshot.url,
                "description": (
                    f"**Status:** {'IN STOCK ✅' if snapshot.in_stock else 'OUT OF STOCK ❌'}\n\n"
                    f"**Sizes:**\n{sizes_str}\n\n"
                    f"**Change:** {change}"
                ),
            }
        ],
    }

    r = requests.post(webhook_url, json=payload, timeout=20)
    r.raise_for_status()


def parse_args():
    p = argparse.ArgumentParser(description="Nahmias product monitor -> Discord webhook")
    p.add_argument("--url", "-u", help="Product URL to monitor", required=True)
    p.add_argument("--webhook", "-w", help="Discord webhook URL", required=True)
    p.add_argument("--state", "-s", default="state.json", help="Path to state file")
    p.add_argument("--interval", "-i", type=int, default=30, help="Base polling interval in seconds")
    return p.parse_args()


def main():
    args = parse_args()
    product_url = args.url
    webhook_url = args.webhook
    state_path = args.state

    print(f"Monitoring: {product_url}")
    print(f"State file: {state_path}")

    while True:
        try:
            html = fetch_html(product_url)
            snap = parse_stock_from_html(product_url, html)

            curr = snapshot_to_dict(snap)
            prev = load_state(state_path)

            change = diff(prev, curr)
            if change:
                print(f"Change detected: {change}")
                try:
                    send_discord_webhook(webhook_url, snap, change)
                    print("Discord webhook sent")
                except Exception as e:
                    print(f"Failed to send webhook: {e}")
                # Save state after an alert to avoid spamming
                save_state(state_path, curr)
            else:
                print("No change")

        except Exception as e:
            print(f"[error] {e}")

        # Respectful jitter
        sleep_s = args.interval + random.randint(0, max(1, int(args.interval * 0.2)))
        time.sleep(sleep_s)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Exiting...")
        sys.exit(0)
