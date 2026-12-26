"""A tiny shopping cart."""


def line_total(price: int, quantity: int) -> int:
    if quantity < 0:
        raise ValueError("quantity must not be negative")
    return price * quantity


def total(lines: list[tuple[int, int]]) -> int:
    return sum(line_total(price, quantity) for price, quantity in lines)


def untested_discount(price: int) -> int:
    return price // 10
