import { describe, expect, it } from 'vitest';
import { parseKeyPoints, pointsFromScenes } from '../cardEngine';

describe('parseKeyPoints', () => {
  it('splits an optional [LABEL] from the text and keeps at most three', () => {
    expect(parseKeyPoints(['[The Fund] Paid into the Ghana Sports Fund', 'No label here', '', '[X] three', '[Y] four'])).toEqual([
      { label: 'THE FUND', text: 'Paid into the Ghana Sports Fund' },
      { label: '', text: 'No label here' },
      { label: 'X', text: 'three' },
    ]);
  });

  it('drops a label with no text after it', () => {
    expect(parseKeyPoints(['[THE LAUNCH]', '  '])).toEqual([]);
  });
});

describe('pointsFromScenes', () => {
  // The $13m stat card from 2026-12-06-pm.
  const scenes = [
    '[THE MONEY] $13 million World Cup payout',
    '[THE DECISION] Shared across all teams',
    "[THE SOURCE] Ghana's 2026 World Cup place",
    '[THE FUND] Into the Ghana Sports Fund',
    "[WHAT'S NEXT] Fund launches December 10",
  ];

  it('skips captions that repeat the stat number and keeps the next three', () => {
    expect(pointsFromScenes(scenes, "Black Stars' World Cup money for all teams", '$13m')).toEqual([
      '[THE DECISION] Shared across all teams',
      "[THE SOURCE] Ghana's 2026 World Cup place",
      '[THE FUND] Into the Ghana Sports Fund',
    ]);
  });

  it('skips a caption that only restates the headline', () => {
    const points = pointsFromScenes(['[THE STORY] BoG admits GH¢5 note error', '[THE FIX] Corrected in future print runs'], 'BoG admits spelling error on new GH¢5 note');
    expect(points).toEqual(['[THE FIX] Corrected in future print runs']);
  });

  it('returns nothing for a card without video captions', () => {
    expect(pointsFromScenes(undefined, 'Any headline')).toEqual([]);
  });
});
