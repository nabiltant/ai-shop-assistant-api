# ruff: noqa: E501
"""Store-family extractors (Jumia, Magento, PrestaShop, Shopify, WooCommerce, Avito, Decathlon, Sephora, Zara + the
generic platform detection) run on small DOM fixtures through tests/js/fake_dom.js, plus the host -> extractor
mapping on the Python side. The markup is what the platforms emit (best effort: no live Moroccan page was available)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.agent import known_stores
from app.core import device_fetch as df

NODE = shutil.which("node")
JS = Path(__file__).resolve().parent / "js" / "run_extract.js"
pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")


def run(tmp_path, extractor: str, url: str, html: str) -> dict:
    f = tmp_path / "page.html"
    f.write_text(html, encoding="utf-8")
    out = subprocess.run([NODE, str(JS), extractor, url, str(f)], capture_output=True, text=True, timeout=60,
                         encoding="utf-8")
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def page(body: str, head: str = "", title: str = "Results") -> str:
    return f'<html lang="fr"><head><title>{title}</title>{head}</head><body>{body}</body></html>'


def jumia_card(i: int, name: str, price: str, old: str = "") -> str:
    return (f'<article class="prd _fb col c-prd"><a class="core" href="/{name.lower().replace(" ", "-")}-{i}.html" '
            f'data-gtm-name="{name}" data-gtm-price="1" data-gtm-brand="Keychron"><div class="img-c">'
            f'<img class="img" alt="" data-src="https://ma.jumia.is/p/{i}.jpg" src="data:image/gif;base64,xx"></div>'
            f'<div class="info"><h3 class="name">{name}</h3><div class="prc">{price}</div>'
            f'{f"<div class=old>{old}</div>" if old else ""}</div></a></article>')


def test_jumia_cards(tmp_path):
    body = "".join(jumia_card(i, n, p, o) for i, (n, p, o) in enumerate([
        ("Keychron C2 Pro Clavier Mecanique", "1,299.00 Dhs", "1,599.00 Dhs"),
        ("Keychron K2 Clavier Sans Fil", "899.00 Dhs", ""),
        ("Logitech MX Keys S Clavier", "1,150.00 Dhs - 1,300.00 Dhs", "")], start=1))
    res = run(tmp_path, "jumia_search", "https://www.jumia.ma/catalog/?q=clavier", page(f"<section>{body}</section>"))
    items = res["items"]
    assert [i["title"] for i in items][0] == "Keychron C2 Pro Clavier Mecanique" and len(items) == 3
    first = items[0]
    assert first["url"] == "https://www.jumia.ma/keychron-c2-pro-clavier-mecanique-1.html"
    assert first["price"] == 1299.0 and first["original_price"] == 1599.0 and first["currency"] == "MAD"
    assert first["image"] == "https://ma.jumia.is/p/1.jpg" and first["brand"] == "Keychron"
    assert items[2]["price"] == 1150.0  # a price range: the first price
    assert res["page_currency"] == "MAD" and res["ok"] is True


MAGENTO = """
<ol class="products list items product-items">
{cards}
</ol>"""
MAGENTO_CARD = """
<li class="item product product-item"><div class="product-item-info">
<a href="https://www.electroplanet.ma/{slug}.html" class="product-item-photo"><img class="product-image-photo" src="https://www.electroplanet.ma/media/{slug}.jpg" alt="{name}"></a>
<div class="product-item-details"><strong class="product-item-name"><a class="product-item-link" href="https://www.electroplanet.ma/{slug}.html">{name}</a></strong>
<div class="price-box price-final_price">{old}<span class="price-wrapper" data-price-type="finalPrice" data-price-amount="{amount}"><span class="price">{price}</span></span></div>
</div></div></li>"""


def magento_page(rows):
    cards = "".join(MAGENTO_CARD.format(slug=s, name=n, price=p, amount=a, old=(
        f'<span class="old-price"><span class="price-wrapper" data-price-type="oldPrice"><span class="price">{o}</span>'
        f'</span></span>' if o else "")) for s, n, p, a, o in rows)
    return page(MAGENTO.format(cards=cards), title="Résultats de recherche pour 'clavier' - Electroplanet",
                head='<script type="application/ld+json">{"@type":"WebSite","name":"Electroplanet"}</script>'
                     '<meta property="og:title" content="Résultats de recherche pour clavier">')


def test_magento_cards_and_search_page_is_not_a_product(tmp_path):
    html = magento_page([("clavier-logitech-k120", "Clavier Logitech K120 Filaire", "129,00 DH", "129", ""),
                         ("clavier-keychron-k2", "Clavier Keychron K2 Sans fil", "1 199,00 DH", "1199", "1 499,00 DH"),
                         ("clavier-hp-125", "Clavier HP 125 USB", "99,00 DH", "99", "")])
    res = run(tmp_path, "magento_search", "https://www.electroplanet.ma/catalogsearch/result/?q=clavier", html)
    items = res["items"]
    assert len(items) == 3 and all("Résultats" not in i["title"] for i in items)  # never the page itself
    k2 = next(i for i in items if "K2" in i["title"])
    assert k2["price"] == 1199.0 and k2["original_price"] == 1499.0 and k2["currency"] == "MAD"
    assert k2["url"] == "https://www.electroplanet.ma/clavier-keychron-k2.html"
    # the GENERIC extractor recognises the platform too (stores found by the onboarding have no dedicated extractor)
    gen = run(tmp_path, "generic", "https://www.kitea.com/catalogsearch/result/?q=clavier", html)
    assert len(gen["items"]) == 3 and gen["items"][0]["price"] == 129.0


def test_search_page_without_cards_gives_nothing(tmp_path):
    html = page("<h1>Résultats de recherche pour clavier</h1><p>Aucun résultat</p>", title="Résultats de recherche",
                head='<meta property="og:title" content="Résultats de recherche pour clavier | Bricoma">')
    res = run(tmp_path, "magento_search", "https://www.bricoma.ma/catalogsearch/result/?q=clavier", html)
    assert res["items"] == []


def test_prestashop_cards(tmp_path):
    card = ('<article class="product-miniature js-product-miniature" data-id-product="{i}"><div class="thumbnail-container">'
            '<a href="https://shop.example.ma/{i}-{s}.html" class="thumbnail product-thumbnail"><img src="https://shop.example.ma/img/{i}.jpg" alt="{n}"></a>'
            '<div class="product-description"><h3 class="h3 product-title"><a href="https://shop.example.ma/{i}-{s}.html">{n}</a></h3>'
            '<div class="product-price-and-shipping"><span class="regular-price">{o}</span><span class="price">{p}</span></div></div></div></article>')
    rows = [("souris-logitech", "Souris Logitech M185", "149,00 DH", "199,00 DH"), ("souris-hp", "Souris HP X1000", "79,00 DH", ""),
            ("souris-razer", "Souris Razer DeathAdder V2", "599,00 DH", "")]
    body = "".join(card.format(i=i, s=s, n=n, p=p, o=o) for i, (s, n, p, o) in enumerate(rows, start=1))
    res = run(tmp_path, "prestashop_search", "https://shop.example.ma/recherche?controller=search&s=souris", page(body))
    items = res["items"]
    assert len(items) == 3 and items[0]["price"] == 149.0 and items[0]["original_price"] == 199.0
    assert items[0]["currency"] == "MAD" and items[1]["price"] == 79.0


def test_shopify_cards(tmp_path):
    card = ('<div class="product-card"><a href="/products/{s}" class="product-card__link"><img src="//cdn.shopify.com/{s}.jpg" alt="{n}"></a>'
            '<h3 class="product-card__title">{n}</h3><div class="price"><span class="price-item price-item--regular">{p}</span></div></div>')
    rows = [("case-pixel-9-pro", "Coque Pixel 9 Pro Transparente", "149,00 MAD"), ("case-pixel-9", "Coque Pixel 9 Noire", "129,00 MAD")]
    res = run(tmp_path, "shopify_search", "https://store.example.com/search?q=pixel",
              page("".join(card.format(s=s, n=n, p=p) for s, n, p in rows)))
    assert [i["url"] for i in res["items"]] == ["https://store.example.com/products/case-pixel-9-pro",
                                                "https://store.example.com/products/case-pixel-9"]
    assert res["items"][0]["price"] == 149.0 and res["items"][0]["currency"] == "MAD"
    assert res["items"][0]["image"] == "https://cdn.shopify.com/case-pixel-9-pro.jpg"


def test_woocommerce_cards(tmp_path):
    card = ('<li class="product type-product"><a href="https://shop.example.ma/produit/{s}/" class="woocommerce-LoopProduct-link woocommerce-loop-product__link">'
            '<img src="https://shop.example.ma/{s}.jpg" alt=""><h2 class="woocommerce-loop-product__title">{n}</h2>'
            '<span class="price">{price}</span></a></li>')
    sale = '<del><span class="woocommerce-Price-amount amount"><bdi>399,00&nbsp;DH</bdi></span></del><ins><span class="woocommerce-Price-amount amount"><bdi>299,00&nbsp;DH</bdi></span></ins>'
    reg = '<span class="woocommerce-Price-amount amount"><bdi>199,00&nbsp;DH</bdi></span>'
    html = page(f'<ul class="products columns-4">{card.format(s="a", n="Casque Bluetooth JBL Tune 510", price=sale)}'
                f'{card.format(s="b", n="Casque Filaire Sony MDR", price=reg)}</ul>')
    res = run(tmp_path, "woocommerce_search", "https://shop.example.ma/?s=casque&post_type=product", html)
    a, b = res["items"]
    assert a["price"] == 299.0 and a["original_price"] == 399.0 and b["price"] == 199.0 and b["original_price"] is None
    assert a["currency"] == "MAD"


def test_avito_listing_links(tmp_path):
    def ad(i, title, price):
        return (f'<div class="listing"><a href="https://www.avito.ma/fr/maarif/telephones/{title.lower().replace(" ", "_")}_{i}.htm">'
                f'<img src="https://content.avito.ma/{i}.jpg"><div><p class="title">{title}</p><span>Casablanca</span>'
                f'<span class="price">{price}</span></div></a></div>')
    html = page(ad(11111111, "Google Pixel 9 Pro 256GB", "9 500 DH") + ad(22222222, "Coque Pixel 9", "50 DH")
                + '<a href="/fr/maroc/telephones-et-tablettes-a-vendre">Telephones</a>')
    res = run(tmp_path, "avito_search", "https://www.avito.ma/fr/maroc?q=pixel", html)
    items = res["items"]
    assert [i["title"] for i in items] == ["Google Pixel 9 Pro 256GB", "Coque Pixel 9"]
    assert items[0]["price"] == 9500.0 and items[0]["currency"] == "MAD"
    assert items[0]["url"].endswith("_11111111.htm")


def test_decathlon_cards_and_next_data_fallback(tmp_path):
    dom = ('<div data-testid="product-card"><a href="/p/chaussures-de-running-kalenji/_/R-p-123"><img src="https://contents.mediadecathlon.com/1.jpg" alt="Chaussures running Kalenji">'
           '<h2>Chaussures de running Kalenji Run Active</h2></a><span data-testid="price">249,00 DH</span></div>'
           '<div data-testid="product-card"><a href="/p/short-running/_/R-p-456"><img src="https://contents.mediadecathlon.com/2.jpg" alt="Short running">'
           '<h2>Short de running homme Kalenji</h2></a><span data-testid="price">99,00 DH</span></div>')
    res = run(tmp_path, "decathlon_search", "https://www.decathlon.ma/search?Ntt=running", page(dom))
    assert [i["price"] for i in res["items"]] == [249.0, 99.0] and res["items"][0]["url"].endswith("R-p-123")
    state = {"props": {"pageProps": {"products": [
        {"name": "Tapis de yoga 8mm", "url": "/p/tapis-de-yoga/_/R-p-9", "price": {"amount": 129.0, "currency": "MAD"},
         "image": "https://contents.mediadecathlon.com/y.jpg"},
        {"name": "Haltere 5 kg Domyos", "url": "/p/haltere/_/R-p-8", "price": 89.0}]}}}
    html = page('<div id="__next"></div><script id="__NEXT_DATA__" type="application/json">' + json.dumps(state) + "</script>")
    res = run(tmp_path, "decathlon_search", "https://www.decathlon.ma/search?Ntt=fitness", html)
    assert len(res["items"]) == 2 and res["items"][1]["url"] == "https://www.decathlon.ma/p/haltere/_/R-p-8"


def test_sephora_next_data_and_zara_cards(tmp_path):
    state = {"props": {"pageProps": {"results": [
        {"title": "Fond de teint Fit Me Maybelline", "slug": "x", "pdpUrl": "/p/fit-me-123", "price": "139,00 DH",
         "imageUrl": "https://img.example.com/1.jpg"},
        {"title": "Mascara Lash Sensational", "pdpUrl": "/p/lash-456", "price": "119,00 DH"}]}}}
    html = page('<script id="__NEXT_DATA__" type="application/json">' + json.dumps(state) + "</script>")
    res = run(tmp_path, "sephora_search", "https://www.sephora.ma/search?q=maquillage", html)
    assert [i["price"] for i in res["items"]] == [139.0, 119.0] and res["items"][0]["currency"] == "MAD"
    zara = ('<li class="product-grid-product"><a class="product-link" href="/ma/fr/robe-courte-p01234.html"><img src="https://static.zara.net/1.jpg" alt="Robe courte">'
            '<h2>ROBE COURTE EN POPLINE</h2></a><span class="price-current__amount money-amount__main">299,00 MAD</span></li>'
            '<li class="product-grid-product"><a class="product-link" href="/ma/fr/jupe-p05678.html"><img src="https://static.zara.net/2.jpg" alt="Jupe">'
            '<h2>JUPE MIDI PLISSEE</h2></a><span class="price-current__amount">259,00 MAD</span></li>')
    res = run(tmp_path, "zara_search", "https://www.zara.com/ma/fr/search?searchTerm=robe", page(f"<ul>{zara}</ul>"))
    assert [i["price"] for i in res["items"]] == [299.0, 259.0] and res["items"][0]["currency"] == "MAD"


def test_generic_json_ld_item_list_and_nuxt_state(tmp_path):
    ld = {"@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "item": {"@type": "Product", "name": "Aspirateur Dyson V8", "url": "https://s.example.ma/p/v8",
                                       "offers": {"price": "3999", "priceCurrency": "MAD"}}},
        {"@type": "ListItem", "item": {"@type": "Product", "name": "Aspirateur Rowenta X-Force", "url": "https://s.example.ma/p/xf",
                                       "offers": {"price": "2499", "priceCurrency": "MAD"}}}]}
    html = page("<div>loading</div>", head='<script type="application/ld+json">' + json.dumps(ld) + "</script>")
    res = run(tmp_path, "generic", "https://s.example.ma/recherche?q=aspirateur", html)
    assert [i["price"] for i in res["items"]] == [3999.0, 2499.0] and res["page_currency"] == "MAD"
    state = {"data": {"list": [{"name": "Four micro-ondes Samsung 23L", "url": "/p/samsung-23", "price": 1290},
                               {"name": "Four micro-ondes LG 20L", "url": "/p/lg-20", "price": 990}]}}
    html = page('<script type="application/json">' + json.dumps(state) + "</script>")
    res = run(tmp_path, "generic", "https://s.example.ma/recherche?q=four", html)
    assert [i["price"] for i in res["items"]] == [1290.0, 990.0]


def test_extractor_ids_registered_and_mapped_by_host():
    ids = json.loads(subprocess.run([NODE, "-e", "const m=require(process.argv[1]);console.log(JSON.stringify("
                                     "Object.keys(m.extractors)))", str(df.__file__).replace(
                                         "app\\core\\device_fetch.py", "app\\device\\extractor.js").replace(
                                         "app/core/device_fetch.py", "app/device/extractor.js")],
                                    capture_output=True, text=True, timeout=30).stdout)
    for ext in df.STORE_EXTRACTORS.values():
        assert ext in ids, ext
    assert df.extractor_for_host("www.jumia.ma") == "jumia_search" == df.extractor_for_host("jumia.com.eg")
    assert df.extractor_for_host("avito.ma") == "avito_search"
    assert df.extractor_for_host("electroplanet.ma") == "magento_search" == df.extractor_for_host("hmall.ma")
    assert df.extractor_for_host("decathlon.ma") == "decathlon_search"
    assert df.extractor_for_host("random-store.example") == "generic"
    # a store of the onboarding gets its family extractor in the job, the generic one otherwise
    prof = {"id": "u", "country": "MA", "currency": "MAD", "locale": "fr"}
    jumia = {"id": "jumia_ma", "domain": "jumia.ma", "search_url_template": "https://www.jumia.ma/catalog/?q={q}"}
    other = {"id": "x", "domain": "x.example", "search_url_template": "https://x.example/s?q={q}"}
    assert df.build_job(jumia, prof, "search", query="clavier")["extractor"] == "jumia_search"
    assert df.build_job(other, prof, "search", query="clavier")["extractor"] == "generic"
    assert {s["domain"]: s["family"] for s in known_stores.known_stores("MA")}["jumia.ma"] == "jumia"
    assert known_stores.family("kitea.com") == "magento" and known_stores.family("unknown.example") is None


FIX = Path(__file__).resolve().parent / "fixtures"


def test_real_jumia_ma_cards_captured_from_the_live_site(tmp_path):
    """Cards copied from the live jumia.ma (2026-12-19): the title is `div.name`, the price `div.prc`."""
    res = run(tmp_path, "jumia_search", "https://www.jumia.ma/catalog/?q=telephone",
              (FIX / "jumia_ma_real.html").read_text(encoding="utf-8"))
    items = res["items"]
    assert len(items) == 3 and all(i["price"] and i["url"].startswith("https://www.jumia.ma/") for i in items)
    assert items[0]["price"] == 1379 and items[0]["currency"] == "MAD" and items[0]["title"].startswith("Samsung Galaxy A07")


def test_real_electroplanet_cards_use_the_full_title_not_the_truncated_link(tmp_path):
    """electroplanet.ma (Magento) cuts the link text with "..."; the image alt holds the full title."""
    res = run(tmp_path, "magento_search", "https://www.electroplanet.ma/catalogsearch/result/?q=samsung",
              (FIX / "electroplanet_ma_real.html").read_text(encoding="utf-8"))
    items = res["items"]
    assert len(items) == 3 and not any(i["title"].endswith("...") for i in items)
    assert items[0]["price"] == 1449 and items[0]["currency"] == "MAD"
