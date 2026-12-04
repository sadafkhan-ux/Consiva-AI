"""A consent pass that missed while the other pass clicked on the same banner gets one more try, alone (wework.co.in, 3 Dec 2026).

Accept was "not found" on two scans run while the machine was near 97% CPU, and found on every later scan. The second try is kept only when it clicks,
so a banner that really has no Accept (or no Reject) is reported exactly as before. Same rule in the 5-Page agent and the ML Five-Page clone.
"""
import importlib

import pytest

MODULES = ("app.scanner.crawler", "app.ml_five_page.scanner.crawler")


def _result(status: str, tag: str = "first") -> tuple:
    return ([tag], [], status, status == "clicked", 0, None)


@pytest.fixture(params=MODULES)
def crawler(request, monkeypatch):
    mod = importlib.import_module(request.param)
    calls: list[str] = []

    async def fake_pass(browser, root_url, settings, disallowed_prefixes, state, click_fn):
        calls.append(state)
        return fake_pass.answer

    fake_pass.answer = _result("clicked", "second")
    monkeypatch.setattr(mod, "_run_interaction_pass", fake_pass)
    mod._calls, mod._fake = calls, fake_pass
    return mod


async def _retry(mod, accept, reject):
    return await mod._retry_lone_miss(None, "https://x.test/", None, set(), accept, reject)


@pytest.mark.asyncio
@pytest.mark.parametrize("miss", ["not_found", "click_failed"])
async def test_a_missed_accept_is_tried_again_when_reject_clicked(crawler, miss):
    accept, reject = await _retry(crawler, _result(miss), _result("clicked"))
    assert crawler._calls == ["post_accept"]
    assert accept[2] == "clicked" and accept[0] == ["second"]
    assert reject == _result("clicked")


@pytest.mark.asyncio
async def test_a_missed_reject_is_tried_again_when_accept_clicked(crawler):
    accept, reject = await _retry(crawler, _result("clicked"), _result("not_found"))
    assert crawler._calls == ["post_reject"]
    assert reject[2] == "clicked" and accept == _result("clicked")


@pytest.mark.asyncio
async def test_a_second_miss_keeps_the_first_result(crawler):
    crawler._fake.answer = _result("not_found", "second")
    accept, reject = await _retry(crawler, _result("not_found"), _result("clicked"))
    assert crawler._calls == ["post_accept"]
    assert accept == _result("not_found") and reject == _result("clicked")


@pytest.mark.asyncio
@pytest.mark.parametrize("accept_status,reject_status", [
    ("clicked", "clicked"),              # nothing missed
    ("not_found", "not_found"),          # no banner, or none that can be automated: nothing proves a banner was there
    ("page_unreachable", "clicked"),     # the page did not load: not a timing miss on the banner
    ("not_found", "click_failed"),
])
async def test_no_second_try_without_a_lone_miss(crawler, accept_status, reject_status):
    accept, reject = await _retry(crawler, _result(accept_status), _result(reject_status))
    assert crawler._calls == []
    assert (accept, reject) == (_result(accept_status), _result(reject_status))


@pytest.mark.asyncio
async def test_a_second_try_that_raises_never_fails_the_scan(crawler, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("browser gone")

    monkeypatch.setattr(crawler, "_run_interaction_pass", boom)
    accept, reject = await _retry(crawler, _result("not_found"), _result("clicked"))
    assert (accept, reject) == (_result("not_found"), _result("clicked"))
