import { describe, expect, it } from 'vitest';
import { cutFor, rememberFaces } from '../faceCrop';
import type { Size } from '../faceCrop';

/** The part of the photo a cut shows, 0…1 of its width and height. */
function shown(photo: object, size: Size, frame: Size, zoom: number, usual: { x: number; y: number }, clear = 1) {
  const cut = cutFor(photo, size, frame, zoom, usual, clear);
  const cover = Math.max(frame.w / size.w, frame.h / size.h) * zoom;
  const w = frame.w / (size.w * cover);
  const h = frame.h / (size.h * cover);
  return { left: (1 - w) * cut.x, right: (1 - w) * cut.x + w, top: (1 - h) * cut.y, bottom: (1 - h) * cut.y + h * clear };
}

const portrait: Size = { w: 1034, h: 1304 };
const strip: Size = { w: 908, h: 500 }; // the picture on a 'stacked' video slide
const usual = { x: 0.5, y: 0.2 };

describe('a photo is cut around the faces', () => {
  it('stays as it was without faces, and when the usual cut shows them', () => {
    expect(cutFor({}, portrait, strip, 1, usual)).toEqual(usual);
    const photo = {};
    rememberFaces(photo, [[0.45, 0.22, 0.55, 0.32]]);
    expect(cutFor(photo, portrait, strip, 1, usual)).toEqual(usual);
    rememberFaces(photo, []);
    expect(cutFor(photo, portrait, strip, 1, usual)).toEqual(usual);
  });

  it('keeps the chin of a close-up on a slide, and gives up some hair for it', () => {
    // President Mahama's portrait: the strip ended above his chin (Dec 26).
    const photo = {};
    rememberFaces(photo, [[0.3, 0.16, 0.72, 0.56]]);
    const part = shown(photo, portrait, strip, 1, usual);
    expect(part.bottom).toBeGreaterThan(0.56);
    expect(part.top).toBeLessThan(0.2); // the eyes are well inside
  });

  it('keeps the face above the text', () => {
    const photo = {};
    rememberFaces(photo, [[0.42, 0.4, 0.58, 0.56]]);
    const card: Size = { w: 908, h: 720 };
    expect(shown(photo, portrait, card, 1, { x: 0.5, y: 0.1 }, 0.55).bottom).toBeGreaterThan(0.56);
  });

  it('finds somebody standing at the side of a wide photo', () => {
    const photo = {};
    rememberFaces(photo, [[0.86, 0.2, 0.94, 0.36]]);
    const wide: Size = { w: 1600, h: 900 };
    const tall: Size = { w: 1080, h: 1190 };
    expect(shown({}, wide, tall, 1, usual).right).toBeLessThan(0.8);
    expect(shown(photo, wide, tall, 1, usual).right).toBeGreaterThan(0.94);
  });

  it('shows everybody when they fit, else the main face', () => {
    const wide: Size = { w: 1600, h: 900 };
    const faces = [[0.1, 0.3, 0.2, 0.5], [0.4, 0.3, 0.5, 0.48]];
    const near = {};
    rememberFaces(near, faces);
    const both = shown(near, wide, { w: 1080, h: 1000 }, 1, usual);
    expect(both.left).toBeLessThan(0.1);
    expect(both.right).toBeGreaterThan(0.5);
    const far = {};
    rememberFaces(far, [faces[0], [0.85, 0.3, 0.95, 0.48]]);
    const main = shown(far, wide, { w: 1080, h: 1190 }, 1, usual);
    expect(main.left).toBeLessThan(0.1);
  });

  it('moves smoothly while the picture zooms in', () => {
    const photo = {};
    rememberFaces(photo, [[0.3, 0.16, 0.72, 0.56]]);
    let before: number | null = null;
    for (let zoom = 1; zoom <= 1.8; zoom += 0.01) {
      const part = shown(photo, portrait, { w: 908, h: 900 }, zoom, usual, 0.7);
      if (before !== null) expect(Math.abs(part.top - before)).toBeLessThan(0.012);
      before = part.top;
    }
  });
});
