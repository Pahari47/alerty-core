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


def test_the_100_001st_new_key_forgets_the_oldest() -> None:
    limiter = PingRateLimiter(burst=1, clock=_Clock())
    oldest = "oldest"
    assert limiter.allow(oldest) is True
    # Leave it empty so a later True means the key was forgotten, not reused.
    assert limiter.allow(oldest) is False
    for index in range(100_000 - 1):
        limiter.allow(f"key-{index}")
    assert limiter.allow("one-more") is True
    assert limiter.allow(oldest) is True


def test_updating_an_existing_key_does_not_drop_it() -> None:
    limiter = PingRateLimiter(burst=1, clock=_Clock())
    oldest = "oldest"
    assert limiter.allow(oldest) is True
    assert limiter.allow(oldest) is False
    for index in range(100_000 - 1):
        limiter.allow(f"key-{index}")
    assert limiter.allow(oldest) is False
    assert limiter.allow("fresh") is True
    assert limiter.allow(oldest) is False
