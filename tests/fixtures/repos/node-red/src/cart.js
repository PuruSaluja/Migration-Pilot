'use strict';

function lineTotal(price, quantity) {
  if (quantity < 0) throw new RangeError('quantity must not be negative');
  return price * quantity;
}

function total(lines) {
  return lines.reduce((sum, [price, quantity]) => lineTotal(price, quantity), 0);
}

module.exports = { lineTotal, total };
