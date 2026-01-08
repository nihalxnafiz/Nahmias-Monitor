import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Dict, Any, Optional, List
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
)

# If True, fetch_html will use Playwright to render JS pages when needed.
USE_PLAYWRIGHT = False


@dataclass
class StockSnapshot:
    title: str
    url: str
    in_stock: bool
    sizes: Dict[str, int]  # size -> quantity (0 if unknown)
    checkout_url: Optional[str] = None


def load_state(path: str) -> Optional[Dict[str, Any]]:
    """Load the full state file which contains the last snapshot and last_alerts timestamps.

    Returns a dict like: {"snapshot": {...}, "last_alerts": {url: {size: ts}}}
    """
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


def fetch_html_playwright(url: str, timeout: int = 30) -> str:
    """Fetch page HTML using Playwright (synchronous)."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        raise RuntimeError("Playwright is not installed. Install with 'pip install playwright' and run 'python -m playwright install'") from e

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=USER_AGENT)
        page.goto(url, timeout=timeout * 1000, wait_until='networkidle')
        content = page.content()
        browser.close()
        return content


def check_playwright_ready() -> None:
    """Verify Playwright and browsers are installed and usable.

    Raises a RuntimeError with instructions if not ready.
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        raise RuntimeError(
            "Playwright Python package is not installed. Install with: pip install playwright\n"
            "Then install browsers: python -m playwright install"
        )

    # Try launching a short-lived headless browser to ensure browsers are installed.
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            browser.close()
    except Exception:
        raise RuntimeError(
            "Playwright drivers or browsers are not installed or failed to launch.\n"
            "Run: python -m playwright install\n"
            "If this fails in CI or headless environments, ensure necessary system deps are present."
        )


def fetch_html(url: str, timeout: int = 20, use_playwright: Optional[bool] = None) -> str:
    """Fetch HTML using requests by default, or Playwright when use_playwright is True.

    If use_playwright is None, the global USE_PLAYWRIGHT flag determines behavior.
    """
    if use_playwright is None:
        use_playwright = USE_PLAYWRIGHT

    if use_playwright:
        return fetch_html_playwright(url, timeout=max(timeout, 30))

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


def find_checkout_link(soup: BeautifulSoup, base_url: str) -> Optional[str]:
    # Common patterns: <a class="add-to-cart" href="/cart/add/..."> or <form action="/cart/add">
    a = soup.select_one("a.add-to-cart, a[href*='/cart']")
    if a and a.has_attr('href'):
        return urljoin(base_url, a['href'])
    form = soup.find('form', action=True)
    if form and '/cart' in form['action']:
        return urljoin(base_url, form['action'])
    # fallback: look for any anchor with 'checkout' or 'cart' in text
    for a in soup.find_all('a', href=True):
        if 'cart' in a['href'] or 'checkout' in a['href'] or 'buy' in a.get_text('', strip=True).lower():
            return urljoin(base_url, a['href'])
    return None


def parse_listing_for_products(base_url: str, html: str) -> List[Dict[str, str]]:
    """Extract product anchors from a listing/search HTML page.

    Returns a list of dicts with keys: title, url
    """
    soup = BeautifulSoup(html, "html.parser")
    results: List[Dict[str, str]] = []

    # Find anchors that look like product links. Prefers anchors inside .product or .grid-item if present.
    candidates = []
    for sel in (".product a[href]", ".product-item a[href]", ".grid-item a[href]", "a[href]"):
        els = soup.select(sel)
        if els:
            candidates = els
            break

    if not candidates:
        return results

    for a in candidates:
        href = a.get('href')
        if not href:
            continue
        title = a.get_text(" ", strip=True)
        if not title:
            # fallback to title attribute or image alt
            title = a.get('title') or (a.find('img')['alt'] if a.find('img') and a.find('img').has_attr('alt') else '')
        if not title:
            continue
        url = urljoin(base_url, href)
        results.append({"title": title, "url": url})

    # dedupe by url while preserving order
    seen = set()
    out: List[Dict[str, str]] = []
    for item in results:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        out.append(item)
    return out


def fetch_sitemap_urls(sitemap_url: str, max_urls: int = 1000) -> List[str]:
    """Fetch sitemap.xml and return a list of URLs found in <loc> tags. Handles sitemap index files too."""
    try:
        text = fetch_html(sitemap_url, timeout=20)
    except Exception:
        return []
    try:
        root = ET.fromstring(text)
    except Exception:
        return []

    urls: List[str] = []
    # sitemap index
    for child in root.findall('.//{*}sitemap'):
        loc = child.find('{*}loc')
        if loc is not None and loc.text:
            # recursively fetch nested sitemap (but don't loop indefinitely)
            urls.extend(fetch_sitemap_urls(loc.text, max_urls=max_urls))
            if len(urls) >= max_urls:
                return urls[:max_urls]

    # urlset
    for loc in root.findall('.//{*}url/{*}loc'):
        if loc.text:
            urls.append(loc.text.strip())
            if len(urls) >= max_urls:
                break

    return urls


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

        # Try to parse numeric qtys from attributes near size elements
        # e.g., <button data-size="M" data-qty="3">M</button>
        for el in soup.select("[data-size]"):
            name = el.get('data-size')
            if not name:
                continue
            try:
                qty = int(el.get('data-qty') or el.get('data-quantity') or 0)
            except Exception:
                qty = 0
            sizes[str(name)] = qty

        checkout = find_checkout_link(soup, url)
        return StockSnapshot(title=title, url=url, in_stock=in_stock, sizes=sizes, checkout_url=checkout)
    # Fallback HTML heuristics
    text = soup.get_text(" ", strip=True).lower()
    sold_out = "sold out" in text or "out of stock" in text or "sold-out" in text
    sizes = parse_sizes_from_html(soup)

    # Try to parse quantities from nearby attributes
    for el in soup.select("[data-size]"):
        name = el.get('data-size')
        if not name:
            continue
        try:
            qty = int(el.get('data-qty') or el.get('data-quantity') or 0)
        except Exception:
            qty = 0
        sizes[str(name)] = qty

    checkout = find_checkout_link(soup, url)
    return StockSnapshot(title=title, url=url, in_stock=not sold_out, sizes=sizes, checkout_url=checkout)


def snapshot_to_dict(s: StockSnapshot) -> Dict[str, Any]:
    return {"title": s.title, "url": s.url, "in_stock": s.in_stock, "sizes": s.sizes, "checkout_url": s.checkout_url}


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


def send_discord_webhook(webhook_url: str, snapshot: StockSnapshot, change: str, sizes_to_report: Optional[Dict[str, int]] = None) -> None:
    # sizes_to_report: subset of sizes to include in the alert. If None, include all parsed sizes.
    if sizes_to_report is None:
        sizes_to_report = snapshot.sizes

    sizes_lines = []
    for size, qty in sizes_to_report.items():
        if qty > 0:
            sizes_lines.append(f"**{size}**: {qty}")
        else:
            sizes_lines.append(f"**{size}**: _unknown_")
    sizes_str = "\n".join(sizes_lines) if sizes_lines else "_(sizes unknown or not parsed yet)_"

    desc_lines = [
        f"**Status:** {'IN STOCK ✅' if snapshot.in_stock else 'OUT OF STOCK ❌'}",
        "",
        "**Sizes:**",
        sizes_str,
        "",
        f"**Change:** {change}",
        "",
    ]

    # Ensure we always provide a useful checkout link; prefer explicit checkout_url, otherwise fallback to product page
    checkout = snapshot.checkout_url or snapshot.url

    desc_lines.append(f"**Product page:** {snapshot.url}")
    if checkout and checkout != snapshot.url:
        desc_lines.append(f"**Checkout:** {checkout}")

    desc = "\n".join(desc_lines)

    payload = {"content": None, "embeds": [{"title": snapshot.title, "url": snapshot.url, "description": desc}]}

    r = requests.post(webhook_url, json=payload, timeout=20)
    r.raise_for_status()


def parse_args():
    p = argparse.ArgumentParser(description="Nahmias product monitor -> Discord webhook")
    p.add_argument("--url", "-u", help="Product URL to monitor")
    p.add_argument("--webhook", "-w", help="Discord webhook URL (or set NAHMIAS_WEBHOOK env var)")
    p.add_argument("--state", "-s", default="state.json", help="Path to state file")
    p.add_argument("--interval", "-i", type=int, default=30, help="Base polling interval in seconds")
    p.add_argument("--cooldown", "-c", type=int, default=600, help="Cooldown in seconds to avoid duplicate alerts per size")
    p.add_argument("--keywords", "-k", help="Comma-separated keywords to search for in product titles or descriptions (enables keyword scan mode)")
    p.add_argument("--scan-urls", "-S", nargs="+", help="One or more listing/search URLs to scan when using keywords")
    p.add_argument("--use-playwright", action="store_true", help="Use Playwright to render pages (JS-heavy sites). Requires playwright installed and browsers downloaded")
    p.add_argument("--site-base", help="Public site base URL (e.g. https://nahmias.com). When scanning local fixtures, rewrite discovered product URLs to use this base so webhooks reference the live site.")
    p.add_argument("--auto-sitemap", action="store_true", help="Automatically fetch <site-base>/sitemap.xml and scan product sitemaps for product URLs matching keywords")
    p.add_argument("--sitemap", nargs="+", help="One or more sitemap.xml URLs to scan for product pages (can be used instead of --scan-urls)")
    p.add_argument("--max-products", type=int, default=200, help="Maximum number of product URLs to scan per sitemap run")
    return p.parse_args()


def determine_alerts(prev_snapshot: Optional[Dict[str, Any]], curr_snapshot: Dict[str, Any], last_alerts: Dict[str, Dict[str, float]], cooldown: int) -> Dict[str, int]:
    """Return a dict of sizes that should trigger alerts (size -> qty) according to cooldown.

    last_alerts is a mapping: {url: {size: timestamp}}
    """
    now = time.time()
    url = curr_snapshot.get("url")
    prev_sizes = (prev_snapshot or {}).get("sizes", {})
    curr_sizes = curr_snapshot.get("sizes", {})

    to_alert: Dict[str, int] = {}
    url_alerts = last_alerts.get(url, {})

    # If overall in_stock changed, alert for all sizes (subject to cooldown)
    if prev_snapshot is None or prev_snapshot.get("in_stock") != curr_snapshot.get("in_stock"):
        # include all sizes that haven't been alerted recently
        for size, qty in curr_sizes.items():
            last_ts = url_alerts.get(size) or 0
            if now - last_ts >= cooldown:
                to_alert[size] = qty
        # Also mark a special __all__ key if we alerted any
        return to_alert

    # Otherwise check sizes differences (newly added sizes or newly available sizes)
    for size, qty in curr_sizes.items():
        prev_qty = prev_sizes.get(size)
        # If size is new or wasn't present before, consider alerting
        if size not in prev_sizes:
            last_ts = url_alerts.get(size) or 0
            if now - last_ts >= cooldown:
                to_alert[size] = qty
        else:
            # if previously there was some marker of unavailable vs available, we could compare
            # For now, if prev didn't have the size marked as available and curr does, alert
            # Here sizes are 0 (unknown) by default; we treat presence as reason to alert
            if prev_qty != qty:
                last_ts = url_alerts.get(size) or 0
                if now - last_ts >= cooldown:
                    to_alert[size] = qty

    return to_alert


def main():
    args = parse_args()
    global USE_PLAYWRIGHT
    USE_PLAYWRIGHT = getattr(args, 'use_playwright', False)
    if USE_PLAYWRIGHT:
        try:
            check_playwright_ready()
        except RuntimeError as e:
            print(f"Playwright readiness check failed: {e}")
            sys.exit(2)
    webhook_url = args.webhook or os.environ.get("NAHMIAS_WEBHOOK")
    if not webhook_url:
        print("Error: No webhook provided. Use --webhook or set NAHMIAS_WEBHOOK in the environment.")
        sys.exit(2)

    state_path = args.state

    # If keywords provided, operate in keyword/scan mode
    if args.keywords:
        keywords = [k.strip().lower() for k in args.keywords.split(",") if k.strip()]
        if not keywords:
            print("No valid keywords provided")
            sys.exit(2)
        if not args.scan_urls:
            print("Error: --scan-urls is required when using --keywords")
            sys.exit(2)

        print(f"Keyword scan mode enabled. Keywords: {keywords}")
        print(f"Scanning URLs: {args.scan_urls}")

        while True:
            try:
                state = load_state(state_path) or {}
                last_alerts = state.get("last_alerts", {})

                # Build a set of candidate product URLs to check. Sources (in order): --sitemap/--auto-sitemap, --scan-urls
                candidate_urls: List[str] = []
                if getattr(args, 'sitemap', None):
                    for s in args.sitemap:
                        candidate_urls.extend(fetch_sitemap_urls(s, max_urls=args.max_products))
                elif getattr(args, 'auto_sitemap', False) or getattr(args, 'site_base', None):
                    # auto fetch site-base/sitemap.xml
                    if getattr(args, 'site_base', None):
                        sitemap_url = args.site_base.rstrip('/') + '/sitemap.xml'
                        candidate_urls.extend(fetch_sitemap_urls(sitemap_url, max_urls=args.max_products))

                # If scan_urls provided, also parse those listing pages for immediate product anchors
                if getattr(args, 'scan_urls', None):
                    for scan_url in args.scan_urls:
                        try:
                            html = fetch_html(scan_url)
                            products = parse_listing_for_products(scan_url, html)
                            for p in products:
                                candidate_urls.append(p['url'])
                        except Exception as e:
                            print(f"Failed to fetch/parse scan URL {scan_url}: {e}")

                # Deduplicate while preserving order
                seen_urls = set()
                candidate_urls = [u for u in candidate_urls if u and (u not in seen_urls and not seen_urls.add(u))]

                # Cap to max_products
                candidate_urls = candidate_urls[: args.max_products]

                for prod_url in candidate_urls:
                    # If a site-base is provided, rewrite local/fixture URLs to use the public base
                    if getattr(args, 'site_base', None):
                        try:
                            parsed = urlparse(prod_url)
                            base = args.site_base.rstrip('/')
                            new_url = base + parsed.path
                            if parsed.query:
                                new_url = new_url + '?' + parsed.query
                            prod_url = new_url
                        except Exception:
                            pass

                    # Fetch product page and parse full stock info
                    try:
                        prod_html = fetch_html(prod_url)
                        snap = parse_stock_from_html(prod_url, prod_html)
                    except Exception as e:
                        print(f"Failed to fetch/parse product {prod_url}: {e}")
                        continue

                    # Keyword match on snapshot title and description
                    title_lower = (snap.title or '').lower()
                    matched = [k for k in keywords if k in title_lower or k in prod_url.lower()]
                    if not matched:
                        continue

                    now = time.time()
                    last_alerts = state.get("last_alerts", {})
                    url_alerts = last_alerts.get(prod_url, {})
                    last_found = url_alerts.get("__found__", 0)
                    if now - last_found < args.cooldown:
                        print(f"Skipping {prod_url} (found recently)")
                        continue

                    # Send webhook for the matched product
                    try:
                        change = f"keyword match: {', '.join(matched)}"
                        send_discord_webhook(webhook_url, snap, change)
                        print(f"Sent webhook for {prod_url} (keywords: {matched})")
                        # update last_alerts
                        last_alerts.setdefault(prod_url, {})
                        last_alerts[prod_url]["__found__"] = now
                        save_state(state_path, {"snapshot": state.get("snapshot"), "last_alerts": last_alerts})
                    except Exception as e:
                        print(f"Failed to send webhook for {prod_url}: {e}")
                        now = time.time()
                        url_alerts = last_alerts.get(prod_url, {})
                        last_found = url_alerts.get("__found__", 0)
                        if now - last_found < args.cooldown:
                            print(f"Skipping {prod_url} (found recently)")
                            continue

                        # Fetch product page and parse full stock info
                        try:
                            prod_html = fetch_html(prod_url)
                            snap = parse_stock_from_html(prod_url, prod_html)
                        except Exception as e:
                            print(f"Failed to fetch/parse product {prod_url}: {e}")
                            continue

                        # Send webhook for the matched product
                        try:
                            change = f"keyword match: {', '.join(matched)}"
                            send_discord_webhook(webhook_url, snap, change)
                            print(f"Sent webhook for {prod_url} (keywords: {matched})")
                            # update last_alerts
                            last_alerts.setdefault(prod_url, {})
                            last_alerts[prod_url]["__found__"] = now
                            save_state(state_path, {"snapshot": state.get("snapshot"), "last_alerts": last_alerts})
                        except Exception as e:
                            print(f"Failed to send webhook for {prod_url}: {e}")

                # Respectful jitter between scans
                sleep_s = args.interval + random.randint(0, max(1, int(args.interval * 0.2)))
                time.sleep(sleep_s)

            except KeyboardInterrupt:
                print("Exiting keyword scan mode...")
                sys.exit(0)
            except Exception as e:
                print(f"[error] {e}")
                time.sleep(5)

    # Otherwise run normal single-product monitor (existing behavior)
    product_url = args.url
    if not product_url:
        print("Error: No product URL provided. Use --url or use --keywords mode.")
        sys.exit(2)

    print(f"Monitoring: {product_url}")
    print(f"State file: {state_path}")

    while True:
        try:
            html = fetch_html(product_url)
            snap = parse_stock_from_html(product_url, html)

            curr = snapshot_to_dict(snap)
            state = load_state(state_path) or {}
            prev_snapshot = state.get("snapshot")
            last_alerts = state.get("last_alerts", {})

            # Determine which sizes (if any) to alert about
            to_alert = determine_alerts(prev_snapshot, curr, last_alerts, args.cooldown)

            if to_alert:
                change = diff(prev_snapshot, curr) or "changes detected"
                # send an alert containing only the sizes_to_report
                try:
                    send_discord_webhook(webhook_url, snap, change, sizes_to_report=to_alert)
                    print("Discord webhook sent for sizes:", list(to_alert.keys()))
                    # update last_alerts timestamps for alerted sizes
                    now = time.time()
                    last_alerts.setdefault(curr["url"], {})
                    for size in to_alert.keys():
                        last_alerts[curr["url"]][size] = now
                    # Save snapshot and last_alerts
                    save_state(state_path, {"snapshot": curr, "last_alerts": last_alerts})
                except Exception as e:
                    print(f"Failed to send webhook: {e}")
            else:
                # No alert necessary; still save the latest snapshot so diffs work next time
                save_state(state_path, {"snapshot": curr, "last_alerts": last_alerts})
                print("No alert (no new sizes within cooldown)")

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
