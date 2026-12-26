import { describe, expect, it } from 'vitest';
import { captionAlpha, phraseBreak, spacedStarts, subtitleChunks } from '../videoScenes';

const groups = (line: string) => {
  const words = line.split(' ');
  return subtitleChunks(words).map((chunk) => chunk.map((i) => words[i]).join(' '));
};

describe('subtitleChunks', () => {
  it('never ends a caption group on a word that leans on the next one', () => {
    // Dec 24 Eastwood video: "HE BECAME A" / "OF DOLLARS AND"
    const out = groups('He became a superstar in Westerns like A Fistful of Dollars and The Good, the Bad and the Ugly, then Dirty Harry.');
    for (const g of out.slice(0, -1)) {
      expect(g.split(' ').pop()?.toLowerCase().replace(/[^a-z]/g, '')).not.toMatch(/^(a|an|the|of|in|and|like)$/);
    }
    expect(out).toContain('He became');
  });

  it('keeps every word exactly once, in order', () => {
    const line = 'Behind the camera he directed forty films and won four Academy Awards, for Unforgiven and Million Dollar Baby.';
    expect(groups(line).join(' ')).toBe(line);
  });

  it('still ends a group at a pause and keeps groups short', () => {
    const out = groups('Hollywood legend Clint Eastwood has died at 96. His family says he died of natural causes.');
    expect(out.some((g) => g.endsWith('96.'))).toBe(true);
    expect(Math.max(...out.map((g) => g.split(' ').length))).toBeLessThanOrEqual(3);
  });

  it('keeps the last word of a phrase with it', () => {
    // Dec 26 Deep Dive: "THE 1990 GULF" / "WAR,"
    expect(groups('Shock since the 1990 Gulf War, with importers paying.')).toContain('the 1990 Gulf War,');
  });

  it('keeps an amount in one caption', () => {
    // Dec 26 test: "OVER ABOUT 3.17" / "MILLION CEDIS" and "TO ALL 18" / "CHARGES"
    const plea = groups('He pleaded not guilty to all 18 charges over about 3.17 million cedis in COCOBOD road contract cheques.');
    expect(plea).toEqual(['He pleaded', 'not guilty', 'to all 18 charges', 'over about', '3.17 million cedis', 'in COCOBOD road', 'contract cheques.']);
    expect(groups('The court granted him bail of 15 million cedis, with three sureties.')).toContain('of 15 million cedis,');
    expect(groups('Prosecutors want him to repay fifteen million cedis before March.')).toContain('fifteen million cedis');
  });

  it('lets a year and a finished amount stand alone', () => {
    expect(groups('A dollar cost 10.45 cedis when 2026 began and prices rose 13% in Accra.')).toEqual(
      ['A dollar cost', '10.45 cedis', 'when 2026 began', 'and prices rose', '13% in Accra.']);
  });
});

describe('spacedStarts', () => {
  it('shows captions one after the other, each long enough to read', () => {
    // Dec 26 Deep Dive: "bill hit" and "6.37 billion" came back with one time and were printed over each other
    const out = spacedStarts([0, 1000, 1000, 1200, 3000], 450);
    out.slice(1).forEach((t, i) => expect(t - out[i]).toBeGreaterThanOrEqual(450));
    expect(out[0]).toBe(0);
    expect(out[4]).toBe(3000);
  });

  it('leaves captions that already stay long enough where the voice puts them', () => {
    expect(spacedStarts([0, 900, 2000], 450)).toEqual([0, 900, 2000]);
  });
});

describe('captionAlpha', () => {
  // Dec 26: "CHEQUES INTO IT." and "MR AKPALOO DENIES" were mixed together in the fade between two slides
  const band = (y: number) => ({ x: 0, y, w: 900, h: 120 });
  const said = { words: ['Mr'], starts: [0] };

  it('holds the caption while a slide with a caption in the same place comes in', () => {
    expect(captionAlpha({ subRect: band(1250) }, { subRect: band(1250), subtitle: said }, 0.7)).toBe(1);
  });

  it('lets it go with its slide before the closing card, or when the next caption sits elsewhere', () => {
    expect(captionAlpha({ subRect: band(1250) }, {}, 0.7)).toBeCloseTo(0.3);
    expect(captionAlpha({ subRect: band(680) }, { subRect: band(1250), subtitle: said }, 1)).toBe(0);
  });

  it('is fully there outside a slide change', () => {
    expect(captionAlpha({ subRect: band(1250) }, null, 0)).toBe(1);
  });
});

describe('whole-phrase captions', () => {
  const phrases = (line: string) => {
    const words = line.split(' ');
    return subtitleChunks(words, { most: 7, chars: 36, comma: 4 }).map((chunk) => chunk.map((i) => words[i]).join(' '));
  };

  it('shows longer phrases and keeps every word once', () => {
    const line = 'In Africa, 32 humanitarian groups warned of higher fuel bills, and the cedi lost 10.6% by November.';
    const out = phrases(line);
    expect(out.join(' ')).toBe(line);
    expect(Math.max(...out.map((g) => g.split(' ').length))).toBeGreaterThan(3);
    expect(Math.max(...out.map((g) => g.split(' ').length))).toBeLessThanOrEqual(7);
  });

  it('does not leave the last word of a sentence alone', () => {
    expect(phrases('Aid organisations warned of higher fuel bills.').every((g) => g.includes(' '))).toBe(true);
  });

  it('does not strand two words before an early comma', () => {
    expect(phrases('In Africa, 32 countries paid more.')[0]).toBe('In Africa, 32 countries paid more.');
  });

  it('breaks a phrase into two even lines, and leaves a short one on one line', () => {
    expect(phraseBreak([100, 100, 100, 100], 10, 300)).toBe(2);
    expect(phraseBreak([300, 60, 60, 60, 60], 10, 400)).toBe(1);
    expect(phraseBreak([100, 100], 10, 300)).toBe(2); // = one line
    expect(phraseBreak([250, 250], 10, 300)).toBe(1); // too wide for one
  });
});
