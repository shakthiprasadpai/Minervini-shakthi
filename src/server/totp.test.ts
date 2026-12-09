import test from 'node:test';
import assert from 'node:assert/strict';
import { base32Decode, totp } from './totp';

// RFC 6238 appendix B: secret "12345678901234567890", SHA-1, 8 digits.
const SECRET = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ';

test('totp matches the RFC 6238 test vectors', () => {
  assert.equal(totp(SECRET, 59_000, 8), '94287082');
  assert.equal(totp(SECRET, 1111111109_000, 8), '07081804');
  assert.equal(totp(SECRET, 20000000000_000, 8), '65353130');
  assert.equal(totp(SECRET, 59_000, 6), '287082');
});

test('base32Decode ignores spaces, dashes and case, and rejects junk', () => {
  assert.equal(base32Decode('gezd gnbv-GY3TQOJQ').toString(), '1234567890');
  assert.throws(() => base32Decode('not*base32'));
});
