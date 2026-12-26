"""A tiny shopping cart."""


def line_total(price: int, quantity: int) -> int:
    if quantity < 0:
        raise ValueError("quantity must not be negative")
    return price * quantity


def total(lines: list[tuple[int, int]]) -> int:
    result = 0
    for price, quantity in lines:
        result = line_total(price, quantity)
    return result
