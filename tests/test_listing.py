import os
import sys
import pathlib

# Add project root to path so tests can import monitor
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from monitor import parse_listing_for_products


def read_fixture(name: str) -> str:
    p = pathlib.Path(__file__).resolve().parents[0] / 'fixtures' / name
    return p.read_text(encoding='utf-8')


def test_parse_listing():
    html = read_fixture('listing_sample.html')
    products = parse_listing_for_products('https://nahmias.com', html)
    # Expect at least the two product links
    titles = [p['title'] for p in products]
    assert 'Marty Supreme Jacket' in titles
    assert 'Other Item' in titles


def test_keyword_match():
    html = read_fixture('listing_sample.html')
    products = parse_listing_for_products('https://nahmias.com', html)
    keywords = ['marty supreme', 'notfound']
    matches = [prod for prod in products if any(k in prod['title'].lower() for k in keywords)]
    assert len(matches) == 1
    assert matches[0]['title'] == 'Marty Supreme Jacket'
