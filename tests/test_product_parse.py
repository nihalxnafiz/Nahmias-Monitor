import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from monitor import parse_stock_from_html


def read_fixture(name: str) -> str:
    p = pathlib.Path(__file__).resolve().parents[0] / 'fixtures' / name
    return p.read_text(encoding='utf-8')


def test_parse_jsonld_product():
    html = read_fixture('product_sample_jsonld.html')
    snap = parse_stock_from_html('https://nahmias.com/product/marty-jacket', html)
    assert 'Marty Supreme Jacket' in snap.title
    assert snap.in_stock is True
    assert 'Marty Supreme Jacket - S' in snap.sizes or 'S' in snap.sizes


def test_parse_soldout_product():
    html = read_fixture('product_sample_soldout.html')
    snap = parse_stock_from_html('https://nahmias.com/product/soldout', html)
    assert 'Sold Out Jacket' in snap.title
    assert snap.in_stock is False
