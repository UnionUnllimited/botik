"""Router renewal: the token is taken from whatever the router sends."""

from api.routes.router_pay import _token


def test_token_from_full_link():
    assert _token("https://sub-routers.example/api/sub/AbC123xyz") == "AbC123xyz"


def test_token_from_tail_and_trailing_slash():
    assert _token("AbC123xyz") == "AbC123xyz"
    assert _token("https://sub.example/api/sub/AbC123xyz/") == "AbC123xyz"


def test_token_ignores_query():
    assert _token("https://sub.example/api/sub/AbC123xyz?flag=1") == "AbC123xyz"


def test_token_empty():
    assert _token("") == ""
