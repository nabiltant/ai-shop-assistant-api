from app.core import product_link
from tests.test_assistant import _say
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture

TEMU = ("https://www.temu.com/ma-en/8pcs-hard-minnow-floating-lure-minnow-bait-wobbler-jerkbait-crank-fishing-lures-"
        "artificial--spinning-bait-g-601102769888347.html?oak_mp_inf=abc&thumb_url=https%3A%2F%2Fimg.kwcdn.com%2Fa.jpg")


def test_the_name_is_read_from_the_link():
    text = product_link.read(TEMU)
    assert text == "hard minnow floating lure bait wobbler"
    assert "http" not in text
    assert product_link.read(f"find this {TEMU}").startswith("find this ")


def test_links_without_a_name_and_plain_messages():
    assert product_link.read("https://www.aliexpress.com/item/1005006.html") == ""
    assert product_link.read("bass lures on temu") is None


async def test_a_pasted_link_becomes_an_offer_for_its_product(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    m = await _say(fake, conv, TEMU)
    assert m["metadata"]["type"] == "research_offer", m
    offer = m["metadata"]["offer"]
    assert "lure" in offer["query"] and "http" not in offer["query"] and not offer.get("stores")
