import { describe, expect, it } from 'vitest';
import type { CardOptions } from '../cardEngine';
import { openerCut, openerView, shareOpenerClip } from '../videoScenes';
import type { BeatClip, VideoScene } from '../videoScenes';

const photo = { width: 1200, height: 800 } as HTMLImageElement;
const clip = (src: string, duration: number, start = 0, videoWidth = 1920) =>
  ({ video: { src, currentSrc: src, duration, videoWidth, videoHeight: 1080 } as HTMLVideoElement, label: '', start, real: true }) as BeatClip;
const options = { photo } as CardOptions;
const scene = (extra: Partial<VideoScene>) => ({ durationMs: 5000, kind: 'beat', ...extra }) as VideoScene;

describe('the opening card moves', () => {
  it('changes its picture around halfway, and never in a very short opener', () => {
    expect(openerCut(3000)).toBeNull();
    expect(openerCut(3500)).toBe(1800);
    expect(openerCut(5000)).toBe(2500);
    expect(openerCut(9000)).toBe(3000);
  });

  it('settles, pushes in, then cuts to a closer crop of the photo', () => {
    const at = (ms: number) => openerView({ options, clip: null }, ms, 5000)!.zoom;
    expect(at(0)).toBeCloseTo(1.12);
    expect(at(700)).toBeLessThan(1.02);
    expect(at(2400)).toBeGreaterThan(at(700));
    expect(at(2500) - at(2499)).toBeGreaterThan(0.25);
    expect(openerView({ options, clip: null }, 2500, 5000)!.anchorY).toBe(0.2);
  });

  it('cuts to the story footage when there is some, once it has loaded', () => {
    const footage = clip('a.mp4', 20);
    expect(openerView({ options, clip: footage }, 2000, 5000)!.source).toBe(photo);
    expect(openerView({ options, clip: footage }, 2600, 5000)!.source).toBe(footage.video);
    expect(openerView({ options, clip: clip('a.mp4', 20, 0, 0) }, 2600, 5000)!.source).toBe(photo);
    expect(openerView({ options: {} as CardOptions, clip: footage }, 2600, 5000)).toBeUndefined();
  });
});

describe('footage shared by the opener and its slide', () => {
  const build = (length: number, openerMs = 5000) => {
    const scenes = [
      scene({ kind: 'hero', durationMs: openerMs, opener: { options, clip: clip('a.mp4', length) } }),
      scene({ clip: clip('stock.mp4', 30) }),
      scene({ durationMs: 8000, clip: clip('a.mp4', length, 1) }),
    ];
    shareOpenerClip(scenes);
    return scenes;
  };

  it('goes on in the slide where the opener left it', () => {
    const scenes = build(20);
    expect(scenes[0].opener!.clip).not.toBeNull();
    expect(scenes[2].clip!.start).toBeCloseTo(3.5);
    expect(scenes[1].clip!.start).toBe(0);
  });

  it('stays out of the opener when the clip is too short for both, or the opener is', () => {
    expect(build(9)[0].opener!.clip).toBeNull();
    expect(build(9)[2].clip!.start).toBe(1);
    expect(build(20, 3000)[0].opener!.clip).toBeNull();
  });
});
