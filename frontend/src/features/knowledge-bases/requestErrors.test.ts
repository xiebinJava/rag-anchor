import { expect, test } from 'vitest'
import { ApiError } from '@/lib/api/client'
import {
  errorMessage,
  isUncertainWrite,
  previewFailure,
  validationFieldErrors,
} from './requestErrors'

test.each([
  [undefined, true],
  [408, true],
  [500, true],
  [503, true],
  [409, false],
  [422, false],
])('U04 unknown write status %s is classified as %s', (status, expected) => {
  expect(isUncertainWrite(new ApiError('example', status))).toBe(expected)
})
test('U04 a lost connection has an uncertain result', () => {
  expect(isUncertainWrite(new Error('connection lost'))).toBe(true)
})
test.each([
  ['preview expired', 'expired'],
  ['preview already consumed', 'consumed'],
  ['preview content hash mismatch', 'changed'],
  ['preview config hash mismatch', 'changed'],
  ['knowledge base is not active: example', 'library_inactive'],
  ['knowledge base not found: example', 'library_missing'],
  ['preview deleted', 'unavailable'],
])('U05 %s has distinct preview guidance', (message, expected) => {
  expect(previewFailure(new ApiError(message, 409))).toBe(expected)
})
test('U05 file errors retain a dynamic server limit and field identity', () => {
  const error = new ApiError('validation_error', 422, 42201, 'trace-example', [
    {
      loc: ['body', 'file'],
      type: 'value_error',
      msg: 'upload exceeds max size of 2097152 bytes',
    },
  ])
  expect(errorMessage(error)).toContain('2 MB')
  expect(validationFieldErrors(error).file).toContain('服务端限制')
})
