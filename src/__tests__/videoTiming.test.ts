import { describe, expect, it } from 'vitest';
import { closeLine, sceneWeights, spokenWeight, voicePieces } from '../videoExport';
import { closeQuestion, estimatedStarts, wordAt, wordsAlpha } from '../videoScenes';
import { leadingSilence, pauseStarts, tokenMap } from '../voiceTiming';
import { speakable } from '../speakable';

describe('spokenWeight', () => {
  it('counts numbers as longer to say than they look', () => {
    expect(spokenWeight('Polled 5,418 votes')).toBeGreaterThan(spokenWeight('Polled many votes'));
  });

  it('ignores the [LABEL] of a caption', () => {
    expect(spokenWeight('[THE STORY] Parliament approves the budget')).toBe(spokenWeight('Parliament approves the budget'));
  });
});

describe('voicePieces', () => {
  const scenes = ['[A] one', '[B] two'];

  it('puts each spoken piece on its own slide, with the question and sign-off on the closing card', () => {
    const pieces = voicePieces('Budget passed', scenes, ['First line', 'Second line.'], 'Your taxes are going up.', 'Is this fair?');
    expect(pieces).toEqual([
      { slide: 0, text: 'Your taxes are going up.' },
      { slide: 1, text: 'First line.' },
      { slide: 2, text: 'Second line.' },
      { slide: 3, text: 'Is this fair?' },
      { slide: 3, text: 'Follow GreaterNews. News you can trust.' },
    ]);
  });

  it('reads the headline when there is no hook, and asks a default question', () => {
    const pieces = voicePieces('Budget passed', scenes, ['First line', 'Second line']);
    expect(pieces[0]).toEqual({ slide: 0, text: 'Budget passed.' });
    expect(pieces[3].text).toBe('What do you think? Tell us in the comments.');
  });

  it('marks narration that does not match the slides', () => {
    expect(voicePieces('Budget passed', scenes, ['only one line'])[1].slide).toBe(-1);
  });

  it('never says the sign-off twice', () => {
    expect(closeLine('Follow GreaterNews.')).toBe('What do you think? Tell us in the comments.');
  });
});

describe('leadingSilence', () => {
  const rate = 24000;
  // `quiet` ms of silence (with a faint hiss, as some recordings have), then two seconds of sound.
  const recording = (quiet: number, hiss = 0) => Float32Array.from({ length: ((quiet + 2000) * rate) / 1000 }, (_, i) =>
    (i < (quiet * rate) / 1000 ? hiss : 0.3) * Math.sin(i / 5));

  it('finds the first sound and leaves a little air before it', () => {
    expect(leadingSilence(recording(440), rate)).toBe(410);
    expect(leadingSilence(recording(2660), rate)).toBe(2630);
    expect(leadingSilence(recording(530, 0.002), rate)).toBe(500);
  });

  it('cuts nothing from a recording that starts at once, or that is silent', () => {
    expect(leadingSilence(recording(0), rate)).toBe(0);
    expect(leadingSilence(recording(20), rate)).toBe(0);
    expect(leadingSilence(new Float32Array(rate), rate)).toBe(0);
    expect(leadingSilence(new Float32Array(0), rate)).toBe(0);
  });
});

describe('sceneWeights', () => {
  it('gives each slide the length of its own pieces', () => {
    const pieces = voicePieces('Budget passed', ['[A] one', '[B] two'], [
      'A short line.',
      'A much longer narration line that takes far more time to say out loud in the video.',
    ]);
    const weights = sceneWeights(4, pieces)!;
    expect(weights).toHaveLength(4);
    expect(weights[2]).toBeGreaterThan(weights[1] * 3);
  });

  it('returns null when the slides and the spoken lines do not line up', () => {
    expect(sceneWeights(4, voicePieces('Budget passed', ['[A] one', '[B] two'], ['only one line']))).toBeNull();
  });
});

describe('tokenMap (script words -> spoken words)', () => {
  it('maps numbers that are said as several words to where they start', () => {
    const src = 'Brent settled at $90.62 on December 18 after 1 January'.split(' ');
    const dst = speakable(src.join(' ')).split(/\s+/);
    expect(tokenMap(src, dst).map((j) => dst[j])).toEqual(['Brent', 'settled', 'at', 'ninety', 'on', 'December', 'eighteenth', 'after', 'the', 'January']);
  });
});

describe('caption timing', () => {
  it('shows the last word that has started', () => {
    expect(wordAt([0, 300, 700], 0)).toBe(0);
    expect(wordAt([0, 300, 700], 450)).toBe(1);
    expect(wordAt([0, 300, 700], 5000)).toBe(2);
  });

  it('spreads words over the slide when the voice gave no timing', () => {
    const starts = estimatedStarts([4, 4, 8], 2000);
    expect(starts[0]).toBeLessThan(starts[1]);
    expect(starts[2]).toBeLessThan(2000);
  });

  it('takes the question from the spoken close', () => {
    expect(closeQuestion('Should Ghana cut GNPC’s share? Tell us in the comments.')).toBe('Should Ghana cut GNPC’s share?');
    expect(closeQuestion('Share your condolences in the comments.')).toBe('Share your condolences in the comments.');
  });
});

describe('pauseStarts (timing from the audio alone)', () => {
  // 1s talk, 0.5s pause, 2s talk (sample rate 1000 for a small test signal).
  const rate = 1000;
  const signal = (spans: Array<[number, number]>, total: number) => {
    const out = new Float32Array(total * rate);
    spans.forEach(([a, b]) => {
      for (let i = a * rate; i < b * rate; i += 1) out[i] = Math.sin(i) * 0.5;
    });
    return out;
  };

  it('snaps the slide change to the pause between sentences', () => {
    const samples = signal([[0.2, 1.2], [1.7, 3.7]], 4);
    const starts = pauseStarts(samples, rate, [['One', 'two.'], ['Three', 'four', 'five', 'six.']])!;
    expect(starts).toHaveLength(6);
    expect(starts[0]).toBeGreaterThanOrEqual(150);
    expect(starts[0]).toBeLessThanOrEqual(250);
    expect(starts[2]).toBeGreaterThanOrEqual(1650);
    expect(starts[2]).toBeLessThanOrEqual(1750);
  });
});

describe('wordsAlpha', () => {
  it('keeps the closing words away until the slide change is over, then shows them quickly', () => {
    expect(wordsAlpha(0)).toBe(0);
    expect(wordsAlpha(110)).toBeCloseTo(0.5);
    expect(wordsAlpha(220)).toBe(1);
    expect(wordsAlpha(5000)).toBe(1);
  });
});
