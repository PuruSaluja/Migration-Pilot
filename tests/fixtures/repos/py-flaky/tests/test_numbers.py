import pytest

from shop.cart import line_total


@pytest.mark.parametrize("quantity", range(23))
def test_line_total(quantity: int) -> None:
    assert line_total(2, quantity) == 2 * quantity
