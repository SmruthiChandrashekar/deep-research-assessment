import pytest

from app.domain.urls import domain_of, normalize_url


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://Example.org/page/", "https://example.org/page"),
        ("https://example.org/page#section", "https://example.org/page"),
        ("https://example.org/page?utm_source=x&id=3", "https://example.org/page?id=3"),
        ("https://example.org/page?b=2&a=1", "https://example.org/page?a=1&b=2"),
        ("https://example.org:443/page", "https://example.org/page"),
        ("https://example.org/page?fbclid=abc", "https://example.org/page"),
    ],
)
def test_equivalent_urls_normalize_to_the_same_key(a, b):
    assert normalize_url(a) == normalize_url(b)


def test_meaningful_differences_are_kept():
    assert normalize_url("https://example.org/a?id=1") != normalize_url("https://example.org/a?id=2")
    assert normalize_url("http://example.org:8080/a") == "http://example.org:8080/a"


def test_root_path_is_kept():
    assert normalize_url("https://example.org") == "https://example.org/"


def test_domain_strips_www():
    assert domain_of("https://www.Nature.com/articles/x") == "nature.com"
