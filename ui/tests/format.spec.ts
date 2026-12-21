/** Display helpers in $lib/format: the edges where rounding carries over. */
import { test, expect } from '@playwright/test';
import { formatDuration, formatIntegrationTime } from '../src/lib/format';

test('integration time rounds to minutes before splitting off hours', () => {
  expect(formatIntegrationTime(null)).toBe('—');
  expect(formatIntegrationTime(0.5)).toBe('—');
  expect(formatIntegrationTime(42)).toBe('42s');
  expect(formatIntegrationTime(59.7)).toBe('1m');
  expect(formatIntegrationTime(125)).toBe('2m');
  expect(formatIntegrationTime(3590)).toBe('1h');
  expect(formatIntegrationTime(3600 + 30 * 60)).toBe('1h 30m');
  expect(formatIntegrationTime(2 * 3600 - 10)).toBe('2h');
});

test('job duration carries seconds into minutes and minutes into hours', () => {
  const t0 = '2026-12-01T00:00:00Z';
  const at = (sec: number) => new Date(Date.parse(t0) + sec * 1000).toISOString();
  expect(formatDuration(null, null)).toBe('');
  expect(formatDuration(t0, at(0.4))).toBe('<1s');
  expect(formatDuration(t0, at(12.34))).toBe('12.3s');
  expect(formatDuration(t0, at(59.97))).toBe('1m 0s');
  expect(formatDuration(t0, at(75))).toBe('1m 15s');
  expect(formatDuration(t0, at(3 * 3600 + 25 * 60 + 9))).toBe('3h 25m');
});
