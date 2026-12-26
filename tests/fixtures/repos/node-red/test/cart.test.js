'use strict';

const { lineTotal, total } = require('../src/cart');

describe('lineTotal', () => {
  test('multiplies price by quantity', () => {
    expect(lineTotal(3, 4)).toBe(12);
  });

  test('refuses a negative quantity', () => {
    expect(() => lineTotal(3, -1)).toThrow('negative');
  });
});

describe('total', () => {
  test('is zero for an empty cart', () => {
    expect(total([])).toBe(0);
  });

  test('adds one line', () => {
    expect(total([[5, 2]])).toBe(10);
  });

  test('adds several lines', () => {
    expect(total([[5, 2], [1, 3]])).toBe(13);
  });
});
