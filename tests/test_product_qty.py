import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from monitor import parse_stock_from_html


def read_fixture(name: str) -> str:
    p = pathlib.Path(__file__).resolve().parents[0] / 'fixtures' / name
    return p.read_text(encoding='utf-8')


def test_parse_qty_and_checkout():
    html = read_fixture('product_sample_with_qty.html')
    snap = parse_stock_from_html('https://nahmias.com/product/baggy-jeans', html)
    assert 'Baggy Jeans' in snap.title
    assert snap.in_stock is True
    assert snap.sizes.get('S') == 5
    assert snap.sizes.get('M') == 2
    assert snap.checkout_url is not None
