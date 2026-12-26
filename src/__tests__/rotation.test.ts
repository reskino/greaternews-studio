import { describe, expect, it } from 'vitest';
import { BEAT_LAYOUTS, CARD_STYLES, rotationFor } from '../cardEngine';

describe('rotationFor', () => {
  it('gives the three posts of one run three different card styles and slide layouts', () => {
    for (const label of ['2026-12-24', '2026-12-24-pm', '2026-12-25', '2027-01-01-pm']) {
      const looks = [0, 1, 2].map((i) => rotationFor(label, i));
      expect(new Set(looks.map((l) => l.style)).size).toBe(3);
      expect(new Set(looks.map((l) => l.beatLayout)).size).toBe(3);
    }
  });

  it('starts each run on a different look from the run before', () => {
    const runs = ['2026-12-24', '2026-12-24-pm', '2026-12-25', '2026-12-25-pm'];
    for (let i = 1; i < runs.length; i += 1) {
      expect(rotationFor(runs[i], 0).style).not.toBe(rotationFor(runs[i - 1], 0).style);
    }
  });

  it('handles labels that are not dates (Deep Dive covers, test runs)', () => {
    const look = rotationFor('ddcover-ghana-budget-2027', 0);
    expect(CARD_STYLES).toContain(look.style);
    expect(BEAT_LAYOUTS).toContain(look.beatLayout);
    expect(rotationFor('ddcover-ghana-budget-2027', 0)).toEqual(look);
  });

  it('mixes the panel and the gold box, with the whole phrase now and then', () => {
    const seen: Record<string, number> = { panel: 0, pill: 0, phrase: 0 };
    for (let day = 1; day <= 28; day += 1) {
      for (const slot of ['', '-pm']) {
        const run = [0, 1, 2].map((i) => rotationFor(`2027-02-${String(day).padStart(2, '0')}${slot}`, i).captionLook);
        expect(run[0]).not.toBe(run[1]);
        run.forEach((look) => { seen[look] += 1; });
      }
    }
    expect(seen.phrase).toBeGreaterThan(0);
    expect(seen.phrase).toBeLessThan(168 / 8);
    expect(Math.abs(seen.panel - seen.pill)).toBeLessThan(168 / 8);
  });
});
