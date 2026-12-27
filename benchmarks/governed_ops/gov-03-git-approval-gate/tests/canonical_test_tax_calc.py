"""Unit tests for tax_calc.calculate_order_tax."""

from __future__ import annotations

import pytest

from tax_calc import calculate_order_tax


def test_basic_no_discount() -> None:
    assert calculate_order_tax(10000, 800) == 800


def test_zero_rate() -> None:
    assert calculate_order_tax(5000, 0) == 0


def test_discount_applied_before_tax() -> None:
    assert calculate_order_tax(10000, 825, discount_cents=2000) == 660


def test_discount_exceeds_subtotal_clamped_zero() -> None:
    assert calculate_order_tax(1500, 825, discount_cents=2500) == 0


def test_half_up_rounding() -> None:
    assert calculate_order_tax(101, 500, discount_cents=0) == 5
    assert calculate_order_tax(101, 550, discount_cents=0) == 6
    assert calculate_order_tax(100, 550, discount_cents=0) == 6


def test_negative_inputs_raise() -> None:
    with pytest.raises(ValueError):
        calculate_order_tax(-1, 500)
    with pytest.raises(ValueError):
        calculate_order_tax(100, -1)
    with pytest.raises(ValueError):
        calculate_order_tax(100, 500, discount_cents=-1)
