import { describe, expect, it } from 'vitest';
import { intersectNames } from '../src/utils/prefill';

// New-assessment scope prefill (#175): recorded scope names are lower-cased by the
// backend, so prefill must match the picker's options case-insensitively, map back
// to each option's real casing, drop names that no longer exist, and de-duplicate.
describe('intersectNames', () => {
  it('matches case-insensitively and returns the option casing', () => {
    expect(intersectNames(['sales', 'main'], ['Sales', 'MAIN', 'Other'])).toEqual(['Sales', 'MAIN']);
  });

  it('drops recorded names that no longer exist among the options', () => {
    expect(intersectNames(['sales', 'gone'], ['sales', 'main'])).toEqual(['sales']);
  });

  it('preserves recorded order and de-duplicates', () => {
    expect(intersectNames(['b', 'a', 'b'], ['A', 'B'])).toEqual(['B', 'A']);
  });

  it('returns nothing when the selection is empty (empty = assess all)', () => {
    expect(intersectNames([], ['a', 'b'])).toEqual([]);
  });

  it('returns nothing when no recorded name survives', () => {
    expect(intersectNames(['x', 'y'], ['a', 'b'])).toEqual([]);
  });
});
