import { describe, expect, it } from 'vitest';
import { speakable } from '../speakable';

// The same cases as scripts/speakable.py's self-test: the browser and the PC must say numbers alike.
const CASES: Array<[string, string]> = [
  ["elected at the party's 11th National Delegates Congress", "elected at the party's eleventh National Delegates Congress"],
  ['a 2.2-kilometre runway', 'a two point two kilometre runway'],
  ['Vanderpuye polled 5,418 of the 8,887 valid votes, about 61 percent',
    'Vanderpuye polled five thousand four hundred and eighteen of the eight thousand eight hundred and eighty-seven valid votes, about sixty-one percent'],
  ['Public sector pay takes GH¢114.1bn', 'Public sector pay takes one hundred and fourteen point one billion cedis'],
  ['Brent crude settled at $90.62 on December 18', 'Brent crude settled at ninety dollars sixty-two cents on December eighteenth'],
  ['petrol to GH¢12.77 a litre', 'petrol to twelve cedis seventy-seven pesewas a litre'],
  ['a December 2027 referendum', 'a December twenty twenty-seven referendum'],
  ['Kotoko beat Hearts 2-0 at 5pm', 'Kotoko beat Hearts two nil at five p.m.'],
  ['inflation eased to 5.4% from 5.5%', 'inflation eased to five point four percent from five point five percent'],
  ['the 21st and 22nd of December, 1st place, 3rd round', 'the twenty-first and twenty-second of December, first place, third round'],
  ['in 2005 and 1990', 'in two thousand and five and nineteen ninety'],
  ['US$13 million', 'thirteen million dollars'],
  ['On 1 January 2027 the law takes effect.', 'On the first of January twenty twenty-seven the law takes effect.'],
  ['the new GH¢5 note and GH¢1', 'the new five cedi note and one cedi'],
  ['the 2026-27 season', 'the twenty twenty-six to twenty-seven season'],
];

describe('speakable', () => {
  it.each(CASES)('%s', (given, want) => {
    expect(speakable(given)).toBe(want);
  });

  it('leaves text without numbers alone', () => {
    expect(speakable('Parliament has risen for its Christmas recess.')).toBe('Parliament has risen for its Christmas recess.');
  });
});
