import { describe, expect, it } from 'vitest';
import { subtitleChunks } from '../videoScenes';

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
});
