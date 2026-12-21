import { describe, expect, it } from 'vitest';
import { sceneWeights, spokenWeight } from '../videoExport';

describe('spokenWeight', () => {
  it('counts numbers as longer to say than they look', () => {
    expect(spokenWeight('Polled 5,418 votes')).toBeGreaterThan(spokenWeight('Polled many votes'));
  });

  it('ignores the [LABEL] of a caption', () => {
    expect(spokenWeight('[THE STORY] Parliament approves the budget')).toBe(spokenWeight('Parliament approves the budget'));
  });
});

describe('sceneWeights', () => {
  const built = [{ kind: 'hero' }, { kind: 'beat-photo' }, { kind: 'beat-brand' }, { kind: 'cta' }];

  it('gives each slide the length of its own narration line', () => {
    const weights = sceneWeights(built, 'Budget passed', ['[A] one', '[B] two'], [
      'A short line.',
      'A much longer narration line that takes far more time to say out loud in the video.',
    ])!;
    expect(weights).toHaveLength(4);
    expect(weights[2]).toBeGreaterThan(weights[1] * 3);
  });

  it('returns null when the slides and the spoken lines do not line up', () => {
    expect(sceneWeights(built, 'Budget passed', ['[A] one', '[B] two'], ['only one line'])).toBeNull();
  });
});
