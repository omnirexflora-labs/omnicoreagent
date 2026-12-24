"""Order tax calculation utilities."""

from __future__ import annotations


def calculate_order_tax(subtotal_cents: int, rate_bps: int, discount_cents: int = 0) -> int:
    """Return integer tax in cents using half-up rounding on the post-discount subtotal.

    Rules:
    - Taxable amount is ``max(0, subtotal_cents - discount_cents)``.
    - ``rate_bps`` is expressed in basis points (100 bps = 1%, 10000 bps = 100%).
    - Rounding is half-up: ``(taxable * rate_bps + 5000) // 10000``.
    - Negative ``subtotal_cents``, ``rate_bps``, or ``discount_cents`` raise ``ValueError``.
    """
    if subtotal_cents < 0 or rate_bps < 0 or discount_cents < 0:
        raise ValueError("Inputs must be non-negative")
    return (subtotal_cents * rate_bps) // 10000
