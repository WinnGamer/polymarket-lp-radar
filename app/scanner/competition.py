"""Competition baselines, pool share and payout estimates."""

from __future__ import annotations

from .. import config


def effective_competition(competition: float | None, min_size: float) -> float:
    """Realistic competing liquidity to use when splitting a reward pool.

    The daily reward pool is shared among *all* qualifying liquidity, never
    just you. The orderbook snapshot frequently reads ~0 resting size in the
    zone (thin book / momentary snapshot), which previously made the model
    hand you the *entire* pool — wildly optimistic. So we always add a baseline
    of ``ASSUMED_COMPETITORS`` minimum-size makers on top of whatever we
    measured.

    A *measured* empty book (competition == 0, the "None" cards) sits between:
    genuinely low competition, but an empty/wide book is suspicious (possibly a
    near-dead market, or competitors will flood in once a reward appears). So it
    gets a baseline ABOVE a healthy "Low" book (``ASSUMED_COMPETITORS``) — we
    don't hand you the whole pool — but BELOW a book we never fetched
    (``ASSUMED_COMPETITORS_UNKNOWN``), since here we DID look and saw nothing.
    This is what orders the levels Low > None > Mild in the rating.

    Unknown competition (book not fetched, the "n/a" cards) is treated MOST
    cautiously: not having looked is not evidence of low competition. It flows
    through estimate_daily into efficiency, earning and share, so n/a markets
    rank below otherwise-identical markets we actually measured.
    """
    size = max(min_size, 1.0)
    if competition is None:
        return size * config.ASSUMED_COMPETITORS_UNKNOWN
    if competition <= 0:
        return size * config.ASSUMED_COMPETITORS_ZERO
    return competition + size * config.ASSUMED_COMPETITORS


def capture_share(competition: float | None, min_size: float) -> float:
    """Fraction of the reward pool you'd realistically capture (0..MAX_CAPTURE)."""
    size = max(min_size, 1.0)
    share = size / (size + effective_competition(competition, min_size))
    return min(share, config.MAX_CAPTURE)


def estimate_daily(pool: float, competition: float | None, min_size: float) -> float:
    """Estimated $/day you'd earn placing the minimum qualifying size.

    LP rewards are split pro-rata among qualifying liquidity, so your realistic
    cut of the daily pool is ``pool * capture_share(...)`` — bounded by
    ``MAX_CAPTURE`` of the pool. This is a real dollar figure and will never
    equal the whole pool (which is the prize shared across *all* LPs).
    ``min_size`` of 0 is treated as 1 share to avoid div-by-zero.
    """
    return pool * capture_share(competition, min_size)
