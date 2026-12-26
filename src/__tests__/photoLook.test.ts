import { describe, expect, it } from 'vitest';
import { isDrawing, type PhotoPick } from '../imageSearch';
import { drawnPixels, nightPixels, type Pixels } from '../photoLook';

const SIZE = 40;

function picture(pixel: (x: number, y: number) => [number, number, number, number?]): Pixels {
  const data = new Uint8ClampedArray(SIZE * SIZE * 4);
  for (let y = 0; y < SIZE; y += 1) {
    for (let x = 0; x < SIZE; x += 1) {
      const [r, g, b, a = 255] = pixel(x, y);
      data.set([r, g, b, a], (y * SIZE + x) * 4);
    }
  }
  return { data, width: SIZE, height: SIZE };
}
// Camera grain: neighbours are close, seldom the same.
const grain = (x: number, y: number) => ((x * 7919 + y * 104729) % 13) - 6;
const photo = (level: number) => picture((x, y) => [level + grain(x, y), level + grain(y, x), level + grain(x + 3, y)]);

describe('drawnPixels', () => {
  it('knows a crest by its see-through parts and a map by its flat colours', () => {
    expect(drawnPixels([picture((x, y) => (Math.hypot(x - 20, y - 20) < 12 ? [20 + grain(x, y), 30, 90] : [0, 0, 0, 0]))])).toBe(true);
    expect(drawnPixels([picture((x) => (x < 25 ? [200, 60, 60] : [240, 240, 230]))])).toBe(true);
  });

  it('leaves a photo alone, also one with a small plain area', () => {
    expect(drawnPixels([photo(120)])).toBe(false);
    expect(drawnPixels([photo(120), photo(90), photo(60), picture(() => [255, 255, 255])])).toBe(false);
    expect(drawnPixels([])).toBe(false);
  });
});

describe('nightPixels', () => {
  it('finds a city at night with its lights', () => {
    expect(nightPixels(picture((x, y) => (x % 10 === 0 && y > 25 ? [250, 220, 150] : [35, 35, 50])))).toBe(true);
  });

  it('leaves daylight and a dark portrait with a light shirt alone', () => {
    expect(nightPixels(photo(130))).toBe(false);
    expect(nightPixels(picture((x, y) => (y > 28 && x > 8 && x < 32 ? [220, 225, 230] : [45, 38, 34])))).toBe(false);
  });
});

describe('isDrawing', () => {
  const pick = (url: string, graphic?: boolean) => ({ url, graphic }) as PhotoPick;

  it('trusts the picture over its name, and the name when the picture was not read', () => {
    expect(isDrawing(pick('https://upload.wikimedia.org/a/Ghana_Police.png', true))).toBe(true);
    expect(isDrawing(pick('https://upload.wikimedia.org/a/Pope_Leo_XIV_3.png', false))).toBe(false);
    expect(isDrawing(pick('https://example.org/Flag_of_Ghana.svg'))).toBe(true);
    expect(isDrawing(pick('https://example.org/officers.jpg'))).toBe(false);
  });
});
