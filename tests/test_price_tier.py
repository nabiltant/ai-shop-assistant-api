"""A price level in the search ("mid-range") must not remove products; an empty PC case is not a PC."""
from app.core import relevance


def _verdict(title: str, query: str):
    return relevance.judge_local(title, query, mode=relevance.query_mode(query))


def test_price_level_words_are_not_required_in_titles():
    title = "STGAubron Gaming PC Desktop, Ryzen 5 5500, RTX 3050, 16G DDR4, 512G SSD"
    for query in ("mid-range gaming pc", "high end gaming pc", "entry-level gaming pc", "pc gamer milieu de gamme"):
        assert _verdict(title, query).ok, query


def test_empty_pc_case_is_not_a_pc():
    for title in ("NZXT H5 Flow Mid Tower PC Case", "MSI MPG Velox 100R Mid Tower Gaming Case"):
        assert not _verdict(title, "mid-range gaming pc").ok, title
        assert not _verdict(title, "gaming pc").ok, title


def test_full_pc_and_case_searches_still_work():
    assert _verdict("Gaming PC Intel i5 12400F RTX 4060 in ARGB Tower Case", "gaming pc").ok
    assert _verdict("NZXT H5 Flow Mid Tower PC Case", "pc case").ok
