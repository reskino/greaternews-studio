import { describe, expect, it } from 'vitest';
import { planBeats, type BeatClip, type BeatPlan, type BeatReuse } from '../videoScenes';

// planBeats only compares pictures by identity, so plain objects stand in for loaded images and clips.
const image = (name: string) => ({ name }) as unknown as HTMLImageElement;
const clip = (name: string, duration: number): BeatClip => ({ video: { duration, name } as unknown as HTMLVideoElement, label: name, start: 0 });
const reuseOf = (plan: BeatPlan): BeatReuse | null => (plan.kind === 'reuse' ? plan.reuse : null);

describe('planBeats (owner, Dec 25: effects with the same images instead of empty slides)', () => {
  it('keeps own pictures, shows the main photo once, then reuses pictures with effects', () => {
    const a = image('a');
    const b = image('b');
    const main = image('main');
    const plans = planBeats([a, null, b, null, null], 5, main);
    expect(plans.map((plan) => plan.kind)).toEqual(['own', 'main', 'own', 'reuse', 'reuse']);
    expect(plans.map((plan) => reuseOf(plan)?.reuse ?? null)).toEqual([null, null, null, 'split', 'detail']);
    const split = reuseOf(plans[3])!;
    expect(split.second).not.toBeNull();
    expect(split.second).not.toBe(split.photo);
    // A reused picture isn't the one the slide right before it shows.
    expect(split.photo).not.toBe(b);
    expect(reuseOf(plans[4])!.photo).not.toBe(split.photo);
  });

  it('rotates split, detail and pan and alternates the side it looks at', () => {
    const plans = planBeats([image('a'), null, null, null], 4, image('main'));
    const reused = plans.map(reuseOf).filter((item): item is BeatReuse => !!item);
    expect(reused.map((item) => item.reuse)).toEqual(['split', 'detail']);
    expect(reused.map((item) => item.focus)).toEqual([0.25, 0.75]);
  });

  it('never splits with a single picture', () => {
    const plans = planBeats([null, null, null], 3, image('main'));
    expect(plans.map((plan) => plan.kind)).toEqual(['main', 'reuse', 'reuse']);
    expect(plans.slice(1).map((plan) => reuseOf(plan)!.reuse)).toEqual(['detail', 'pan']);
  });

  it('reuses another part of a long clip when the video has only footage', () => {
    const footage = clip('fire', 16);
    const plans = planBeats([footage, null], 2, null);
    const reused = reuseOf(plans[1])!;
    expect(reused.clip?.video).toBe(footage.video);
    expect(reused.clip!.start).toBeGreaterThan(0);
    expect(planBeats([clip('short', 6), null], 2, null).map((plan) => reuseOf(plan)?.clip?.start ?? null)).toEqual([null, 0]);
  });

  it('is text only when the video has no picture at all', () => {
    expect(planBeats([null, null], 2, null).map((plan) => plan.kind)).toEqual(['text', 'text']);
  });
});
