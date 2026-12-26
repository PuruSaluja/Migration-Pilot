import pytest

from shop.cart import line_total, total


def test_line_total() -> None:
    assert line_total(3, 4) == 12


def test_line_total_of_nothing() -> None:
    assert line_total(3, 0) == 0


def test_a_negative_quantity_is_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        line_total(3, -1)


def test_total_of_an_empty_cart() -> None:
    assert total([]) == 0


def test_total_of_one_line() -> None:
    assert total([(5, 2)]) == 10


def test_total_of_several_lines() -> None:
    assert total([(5, 2), (1, 3)]) == 13
