"""The router's own view turned into words for the fleet list."""

from __future__ import annotations

from types import SimpleNamespace

from core.services.routers import router_issues


def _device(state):
    return SimpleNamespace(router_state=state)


def test_old_firmware_reports_nothing():
    assert router_issues(_device(None), paid_by_us=True) == []
    assert router_issues(_device({}), paid_by_us=True) == []


def test_unpaid_on_the_router_while_paid_with_us_means_a_stale_link():
    state = {"status": {"unpaid": True}, "has_sub": True}
    assert router_issues(_device(state), paid_by_us=True) == [
        "роутер считает подписку неоплаченной: отправьте ссылку заново"
    ]
    assert router_issues(_device(state), paid_by_us=False) == ["подписка не оплачена"]


def test_line_and_servers():
    state = {"status": {}, "has_sub": True, "wan_down": True, "all_dead": True}
    assert router_issues(_device(state), paid_by_us=True) == [
        "нет интернета у клиента",
        "серверы VPN не отвечают",
    ]


def test_no_link_at_all():
    assert router_issues(_device({"has_sub": False}), paid_by_us=False) == ["на роутере нет ссылки подписки"]


def test_all_good_is_silent():
    state = {"status": {"unpaid": False, "failopen": False, "error": ""}, "has_sub": True}
    assert router_issues(_device(state), paid_by_us=True) == []
