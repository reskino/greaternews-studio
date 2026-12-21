import { describe, expect, it } from 'vitest';
import { keyWordFlags } from '../captionHighlight';
import { stripSignOff, voiceoverText } from '../videoExport';

const keyed = (text: string) => {
  const flags = keyWordFlags(text);
  return text.split(/\s+/).filter((_, i) => flags[i]);
};

describe('caption keywords (accent-coloured on the reading slides)', () => {
  it('colours acronyms, money and names', () => {
    expect(keyed('GNPC gets a new acting boss')).toEqual(['GNPC']);
    expect(keyed('Ghana lands a $360m World Bank power deal')).toEqual(['$360m', 'World', 'Bank']);
    expect(keyed('Hamis Ussif named acting chief executive')).toEqual(['Hamis', 'Ussif']);
  });

  it('does not colour a whole Title Case or ALL CAPS caption', () => {
    expect(keyed('Ghana Lands A Huge Power Deal Today')).toEqual([]);
    expect(keyed('FUEL PRICES TO FALL 5% IN DECEMBER')).toEqual(['5%']);
  });
});

describe('voiceover script', () => {
  it('says the sign-off exactly once even when the narration already has it', () => {
    const text = voiceoverText('GNPC gets a new acting boss', [], [
      'President Mahama has named Hamis Ussif acting chief executive of the Ghana National Petroleum Corporation.',
      'A permanent chief executive is yet to be named, and GreaterNews will bring you that update. Follow GreaterNews. News you can trust.',
    ]);
    expect(text.match(/follow greaternews/gi)).toHaveLength(1);
    expect(text.match(/news you can trust/gi)).toHaveLength(1);
    expect(text).toContain('GreaterNews will bring you that update. What do you think? Tell us in the comments. Follow GreaterNews. News you can trust.');
    expect(text.endsWith('Follow GreaterNews. News you can trust.')).toBe(true);
    expect(text.startsWith('GNPC gets a new acting boss. President Mahama')).toBe(true);
  });

  it('keeps ordinary sentences that mention GreaterNews', () => {
    expect(stripSignOff('GreaterNews will follow what it means for tourism at home.')).toBe('GreaterNews will follow what it means for tourism at home.');
    expect(stripSignOff('Stay with GreaterNews for updates.')).toBe('');
    expect(stripSignOff('The board meets on Friday. Follow GreaterNews for more.')).toBe('The board meets on Friday.');
  });
});
