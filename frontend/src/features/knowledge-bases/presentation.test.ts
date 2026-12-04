import { expect, test } from 'vitest'
import { safeHttpUrl } from './presentation'

test.each(['https://example.org/manual', 'http://example.org/manual'])(
  'U06 permits an HTTP source %s',
  (value) => {
    expect(safeHttpUrl(value)).toBe(value)
  },
)
test.each([
  'javascript:alert(1)',
  'data:text/html,example',
  'file:///example',
  'upload://example',
  '/relative',
])('U06 rejects an unsafe source %s', (value) => {
  expect(safeHttpUrl(value)).toBeNull()
})
