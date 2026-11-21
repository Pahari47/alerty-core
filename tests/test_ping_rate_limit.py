"""In-memory ping rate limit. No database."""

from __future__ import annotations

from alertify.pings import PingRateLimiter


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_burst_of_two_rejects_the_third_immediate_call() -> None:
    limiter = PingRateLimiter(burst=2, clock=_Clock())
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is False


def test_one_second_refills_one_token_at_sixty_per_minute() -> None:
    clock = _Clock()
    limiter = PingRateLimiter(per_minute=60, burst=2, clock=clock)
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is False
    clock.now += 1
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is False


def test_each_key_has_its_own_full_bucket() -> None:
    limiter = PingRateLimiter(burst=2, clock=_Clock())
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is False
    assert limiter.allow("beta") is True
    assert limiter.allow("beta") is True
    assert limiter.allow("beta") is False


def test_a_full_map_refuses_a_new_key_and_keeps_the_existing_bucket() -> None:
    limiter = PingRateLimiter(burst=1, clock=_Clock())
    oldest = "oldest"
    assert limiter.allow(oldest) is True
    # Leave it empty so a later True would mean the key was reset to full.
    assert limiter.allow(oldest) is False
    for index in range(100_000 - 1):
        limiter.allow(f"key-{index}")
    assert limiter.allow("one-more") is False
    assert limiter.allow(oldest) is False


def test_updating_an_existing_key_does_not_drop_it() -> None:
    limiter = PingRateLimiter(burst=1, clock=_Clock())
    oldest = "oldest"
    assert limiter.allow(oldest) is True
    assert limiter.allow(oldest) is False
    for index in range(100_000 - 1):
        limiter.allow(f"key-{index}")
    assert limiter.allow(oldest) is False
    assert limiter.allow("fresh") is False
    assert limiter.allow(oldest) is False


def test_an_idle_key_expires_and_no_longer_counts_toward_the_cap() -> None:
    clock = _Clock()
    limiter = PingRateLimiter(burst=1, max_keys=1, idle_seconds=600, clock=clock)
    assert limiter.allow("old") is True
    assert limiter.allow("other") is False
    clock.now += 600
    assert limiter.allow("other") is True
    assert limiter.allow("old") is False


def test_retry_after_is_at_least_one_second_when_denied() -> None:
    clock = _Clock()
    limiter = PingRateLimiter(per_minute=60, burst=1, clock=clock)
    assert limiter.allow("alpha") is True
    assert limiter.allow("alpha") is False
    assert limiter.retry_after("alpha") == 1
    clock.now += 0.2
    assert limiter.retry_after("alpha") == 1


def test_an_hourly_budget_refills_by_the_second() -> None:
    clock = _Clock()
    limiter = PingRateLimiter(per_second=5 / 3600, burst=5, clock=clock)
    for _ in range(5):
        assert limiter.allow("email") is True
    assert limiter.allow("email") is False
    clock.now += 3600 / 5
    assert limiter.allow("email") is True
