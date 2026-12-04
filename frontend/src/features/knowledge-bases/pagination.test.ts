import { expect, test } from 'vitest'
import { parsePageOffset } from './pagination'

test.each([
  [null, 0],
  ['invalid', 0],
  ['-20', 0],
  ['25', 20],
  ['2049', 2040],
  ['1e309', 0],
])('U07 offset %s resolves to %s', (value, expected) => {
  expect(parsePageOffset(value, 20)).toBe(expected)
})
