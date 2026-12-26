// Scene renderers for the multi-scene story video. Deliberately SELF-CONTAINED so the card /
// PNG rendering in cardEngine.ts stays untouched — the only thing reused from there is the
// public drawCard() (for the hero scene) and formatSizes. Beat/close slides are drawn here.
//
// One logo per video: the hero card is drawn WITHOUT its own marks (brandMarks: false) and a single
// GN mark sits fixed in the top right corner for the whole clip (drawBrandBug, painted by videoExport.ts),
// clear of the notch and of the side crop tall phones apply to 9:16 video (~6% off each side).
//
// Story beats are built to be read: the beat's photo or news clip sharp in a rounded frame (a
// landscape news photo stretched to fill 9:16 turns into blur), a section chip + progress dashes,
// and the caption left-aligned with names and numbers in the accent colour. The text is its own
// layer so each line slides in after the scene appears.
import type { CaptionLook, CardOptions, PhotoView } from './cardEngine';
import { drawCard, formatSizes, logoRect, topAnchor } from './cardEngine';
import { keyWordFlags } from './captionHighlight';
import { cutFor } from './faceCrop';

const FONT_STACK = "'Poppins', 'IBM Plex Sans', sans-serif";
const BG = '#060606';
/** How long a piece of a beat's text takes to slide in, and the gap between pieces. */
export const ENTRANCE_MS = 520;
const STAGGER_MS = 120;

type Ctx = CanvasRenderingContext2D & { letterSpacing?: string };

export type SceneKind = 'hero' | 'beat-photo' | 'beat-brand' | 'beat-clip' | 'cta';
/** Real news footage for a beat (see newsClips.ts): played inside the beat's media frame. */
// label: logs only, never drawn; source 'news' = licensed newsroom footage (scripts/news_footage.py);
// real = footage of the story itself (own, newsroom or a named Commons clip), not a stock look-alike.
export type BeatClip = { video: HTMLVideoElement; label: string; start: number; credit?: string; source?: 'news'; real?: boolean };
export type BeatMedia = HTMLImageElement | BeatClip | null;
export type Rect = { x: number; y: number; w: number; h: number };
/** A region of a scene's text layer that animates in on its own (staggered entrance). */
export type ScenePiece = Rect & { delayMs: number };
/** The beat's photo / clip window: drawn every frame with a slow push-in. */
// fade: the 'full' layout's edge-to-edge media, whose lower part melts into the dark slide.
// effect / second / focus: a story picture shown again (see planBeats).
export type MediaFrame = Rect & { r: number; photo: HTMLImageElement | null; clip: BeatClip | null; fade?: boolean; shade?: number; clear?: number; effect?: ReuseEffect; second?: HTMLImageElement | null; focus?: number };

/** A slide nothing new fits shows the story's own pictures again with an effect (owner, Dec 25: "we can
 *  use effects with same images with different effects, splits"): 'split' puts two of them side by side,
 *  'detail' is a tight crop of another part of one, 'pan' a slow pan across one. */
export type ReuseEffect = 'split' | 'detail' | 'pan';
export type BeatReuse = { reuse: ReuseEffect; photo: HTMLImageElement | null; clip: BeatClip | null; second: HTMLImageElement | null; focus: number };
/** What a slide shows: its own picture, the card's main photo (once per video), the story's pictures again
 *  with an effect, or text (only when the video has no picture at all). */
export type BeatPlan = { kind: 'own' | 'main' | 'text' } | { kind: 'reuse'; reuse: BeatReuse };

/**
 * hero / cta: `bitmap` is the whole slide (zoomed as one).
 * beats: `bitmap` is the static backdrop (for clips: a tint over the blurred live footage), `frame`
 * is the media window, `overlay` is the text layer whose `pieces` slide in one after another.
 */
export type VideoScene = {
  bitmap: HTMLCanvasElement;
  durationMs: number;
  kind: SceneKind;
  clip?: BeatClip;
  frame?: MediaFrame;
  overlay?: HTMLCanvasElement;
  pieces?: ScenePiece[];
  /** Where this slide's live subtitles go (a band reserved at the bottom of the readable area). */
  subRect?: Rect;
  /** The words spoken during this slide and when each starts (ms into the slide), filled in by the
   *  video timeline from the voice itself, shown as subtitles. */
  subtitle?: { words: string[]; starts: number[] };
  captionLook?: CaptionLook;
  /** The opening card's moving picture: the card is redrawn each frame with its photo area alive. */
  opener?: Opener;
  /** The closing card's words, apart from its background: they wait for the slide change (wordsAlpha). */
  words?: HTMLCanvasElement;
};

/** How visible the closing card's words are, `localMs` into it. During the slide change (0) the last slide's words are
 *  still there: both at once were unreadable for half a second (Dec 26). */
export function wordsAlpha(localMs: number): number {
  return Math.min(1, Math.max(0, localMs / 220));
}

/** What the opening card needs to move: its options, and footage of the story to cut to midway. */
export type Opener = { options: CardOptions; clip: BeatClip | null };

/** When the opener's picture changes (ms into it): a cut to footage, or to a closer crop of the photo.
 *  Around halfway, so something new happens before viewers have seen enough; null = too short to cut. */
export function openerCut(durationMs: number): number | null {
  return durationMs < 3200 ? null : Math.min(3000, Math.max(1800, durationMs / 2));
}

/** The opener's photo area at `localMs`: the photo settles from a closer crop, pushes in slowly, then cuts. */
export function openerView(opener: Opener, localMs: number, durationMs: number): PhotoView | undefined {
  const photo = opener.options.photo;
  if (!photo) return undefined;
  const cut = openerCut(durationMs);
  const after = cut !== null && localMs >= cut;
  const video = opener.clip?.video;
  if (after && video && video.videoWidth > 0) {
    return { source: video, width: video.videoWidth, height: video.videoHeight, zoom: 1 };
  }
  const settle = 1 - Math.pow(1 - Math.min(1, Math.max(0, localMs) / 700), 3);
  const push = 0.06 * Math.min(1, Math.max(0, localMs) / Math.max(1, durationMs));
  // The closer crop trims less off the top, so a face high in the photo stays in the frame.
  return { source: photo, width: photo.width, height: photo.height, zoom: 1 + 0.12 * (1 - settle) + push + (after ? 0.26 : 0), anchorY: after ? (topAnchor(photo.width, photo.height) * 2) / 3 : undefined };
}

/** The story's own footage plays in the opener and goes on in its slide. When the clip is too short for
 *  both, the opener keeps its photo, so nobody sees the same seconds twice in a row. */
export function shareOpenerClip(scenes: VideoScene[]): void {
  const opener = scenes[0]?.opener;
  const clip = opener?.clip;
  if (!opener || !clip) return;
  const cut = openerCut(scenes[0].durationMs);
  const slide = scenes.find((scene) => scene.clip && (scene.clip.video.currentSrc || scene.clip.video.src) === (clip.video.currentSrc || clip.video.src));
  if (cut === null) {
    opener.clip = null;
  } else if (slide?.clip) {
    const next = slide.clip.start + (scenes[0].durationMs - cut) / 1000;
    const length = Number.isFinite(slide.clip.video.duration) ? slide.clip.video.duration : 0;
    if (length - next >= slide.durationMs / 1000) slide.clip = { ...slide.clip, start: next };
    else opener.clip = null;
  }
}

export function isBeatClip(media: BeatMedia | BeatReuse | undefined): media is BeatClip {
  return !!media && typeof media === 'object' && 'video' in media;
}

export function isBeatReuse(media: BeatMedia | BeatReuse | undefined): media is BeatReuse {
  return !!media && typeof media === 'object' && 'reuse' in media;
}

/**
 * Plan every slide: its own picture; else the card's main photo, once; else the story's pictures again
 * with an effect, rotating split / detail / pan and preferring pictures the slides next to it don't show;
 * else (no picture anywhere in the video) text. The video and the render report both use this plan, so
 * the supervisor knows which slides are reused by design.
 */
export function planBeats(beatPhotos: BeatMedia[], count: number, mainPhoto: HTMLImageElement | null): BeatPlan[] {
  const media = Array.from({ length: count }, (_, index) => beatPhotos[index] ?? null);
  const plans: BeatPlan[] = media.map((item) => ({ kind: item ? 'own' : 'text' }));
  const shown: Array<HTMLImageElement | BeatClip | null> = [...media];
  const mainAt = media.findIndex((item) => !item);
  if (mainPhoto && mainAt >= 0) {
    plans[mainAt] = { kind: 'main' };
    shown[mainAt] = mainPhoto;
  }
  const photos: HTMLImageElement[] = [];
  for (const item of [mainPhoto, ...media]) {
    if (item && !isBeatClip(item) && !photos.includes(item)) photos.push(item);
  }
  const clips = media.filter(isBeatClip);
  if (!photos.length && !clips.length) return plans;
  let made = 0;
  plans.forEach((plan, index) => {
    if (plan.kind !== 'text') return;
    const near = new Set([shown[index - 1], shown[index + 1]].filter(Boolean));
    const prefer = <T>(items: T[]) => [...items.filter((item) => !near.has(item as never)), ...items.filter((item) => near.has(item as never))];
    const focus = made % 2 === 0 ? 0.25 : 0.75;
    if (photos.length) {
      const pool = prefer(photos);
      const effects: ReuseEffect[] = pool.length >= 2 ? ['split', 'detail', 'pan'] : ['detail', 'pan'];
      const effect = effects[made % effects.length];
      const first = pool[Math.floor(made / effects.length) % pool.length];
      const second = effect === 'split'
        ? pool.find((photo) => photo !== first && !near.has(photo)) ?? pool.find((photo) => photo !== first) ?? null
        : null;
      plans[index] = { kind: 'reuse', reuse: { reuse: effect, photo: first, clip: null, second, focus } };
      shown[index] = first;
    } else {
      // Footage only: another part of the same clip (when it is long enough), zoomed or panned.
      const base = prefer(clips)[made % clips.length];
      const length = Number.isFinite(base.video.duration) ? base.video.duration : 0;
      const start = length - base.start > 9 ? base.start + Math.min(6, (length - base.start) / 2) : base.start;
      plans[index] = { kind: 'reuse', reuse: { reuse: made % 2 === 0 ? 'detail' : 'pan', photo: null, clip: { ...base, start }, second: null, focus } };
      shown[index] = base;
    }
    made += 1;
  });
  return plans;
}

function makeCanvas(width: number, height: number) {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  return canvas;
}

function roundRect(ctx: Ctx, x: number, y: number, w: number, h: number, r: number) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function easeOutCubic(t: number) {
  return 1 - Math.pow(1 - t, 3);
}

const clamp01 = (t: number) => Math.max(0, Math.min(1, t));
const isTall = (width: number, height: number) => height / width > 1.5;

function mediaSize(source: HTMLImageElement | HTMLVideoElement) {
  if (source instanceof HTMLVideoElement) {
    return { w: source.videoWidth, h: source.videoHeight };
  }
  return { w: source.naturalWidth || source.width, h: source.naturalHeight || source.height };
}

// ---- the one logo -----------------------------------------------------------------------------

function drawLogoMark(ctx: Ctx, x: number, y: number, size: number, logo: HTMLImageElement | null, fill: string, lineWidth: number) {
  roundRect(ctx, x, y, size, size, Math.round(size * 0.22));
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
  ctx.lineWidth = lineWidth;
  ctx.stroke();
  if (logo) {
    const pad = Math.round(size * 0.16);
    const inner = size - pad * 2;
    const scale = Math.min(inner / logo.width, inner / logo.height);
    ctx.drawImage(logo, x + (size - logo.width * scale) / 2, y + (size - logo.height * scale) / 2, logo.width * scale, logo.height * scale);
  } else {
    ctx.fillStyle = '#ffffff';
    ctx.font = `800 ${Math.round(size * 0.42)}px ${FONT_STACK}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('GN', x + size / 2, y + size / 2 + size * 0.03);
  }
}

/** The single GreaterNews mark, fixed for the whole video (the closing card fades it out). */
export function drawBrandBug(ctx: CanvasRenderingContext2D, width: number, height: number, logo: HTMLImageElement | null, alpha = 1) {
  if (alpha <= 0.01) return;
  const r = logoRect(width, height);
  ctx.save();
  ctx.globalAlpha *= alpha;
  ctx.shadowColor = 'rgba(0, 0, 0, 0.35)';
  ctx.shadowBlur = Math.round(width * 0.02);
  drawLogoMark(ctx as Ctx, r.x, r.y, r.w, logo, 'rgba(0, 0, 0, 0.42)', Math.max(3, Math.round(width * 0.004)));
  ctx.restore();
}

// ---- blurred backdrop --------------------------------------------------------------------------

let blurScratch: HTMLCanvasElement | null = null;

/** Cover-fill with a heavily blurred copy of `source` (a photo, or the current frame of a clip). */
export function drawBlurredCover(ctx: CanvasRenderingContext2D, source: HTMLImageElement | HTMLVideoElement, width: number, height: number) {
  const { w: sw, h: sh } = mediaSize(source);
  if (!sw || !sh) return;
  const tw = Math.max(8, Math.round(width / 12));
  const th = Math.max(8, Math.round(height / 12));
  if (!blurScratch) blurScratch = document.createElement('canvas');
  if (blurScratch.width !== tw || blurScratch.height !== th) {
    blurScratch.width = tw;
    blurScratch.height = th;
  }
  const tctx = blurScratch.getContext('2d');
  if (!tctx) return;
  const scale = Math.max(tw / sw, th / sh) * 1.1;
  if ('filter' in tctx) tctx.filter = 'blur(2px)';
  tctx.drawImage(source, (tw - sw * scale) / 2, (th - sh * scale) / 2, sw * scale, sh * scale);
  if ('filter' in tctx) tctx.filter = 'none';
  ctx.save();
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(blurScratch, 0, 0, width, height);
  ctx.restore();
}

// ---- caption text ------------------------------------------------------------------------------

type Word = { text: string; key: boolean };

function wrapWords(ctx: Ctx, words: Word[], maxWidth: number) {
  const space = ctx.measureText(' ').width;
  const lines: Word[][] = [];
  let line: Word[] = [];
  let width = 0;
  for (const word of words) {
    const w = ctx.measureText(word.text).width;
    const extra = line.length > 0 ? space : 0;
    if (line.length > 0 && width + extra + w > maxWidth) {
      lines.push(line);
      line = [word];
      width = w;
    } else {
      line.push(word);
      width += extra + w;
    }
  }
  if (line.length > 0) lines.push(line);
  return lines;
}

type CaptionFit = { lines: Word[][]; fontSize: number; lineHeight: number; height: number };

// Shrink the font until the wrapped caption fits maxLines and maxHeight.
function fitCaption(ctx: Ctx, text: string, opts: { maxWidth: number; maxHeight: number; baseFont: number; minFont: number; maxLines: number }): CaptionFit {
  const raw = text.split(/\s+/).filter(Boolean);
  const flags = keyWordFlags(text);
  const words = raw.map((t, i) => ({ text: t, key: flags[i] ?? false }));
  const factor = 1.16;
  let fontSize = opts.baseFont;
  let lines: Word[][] = [];
  while (fontSize >= opts.minFont) {
    ctx.font = `800 ${fontSize}px ${FONT_STACK}`;
    lines = wrapWords(ctx, words, opts.maxWidth);
    if (lines.length <= opts.maxLines && lines.length * fontSize * factor <= opts.maxHeight) break;
    fontSize -= 4;
  }
  fontSize = Math.max(fontSize, opts.minFont);
  return { lines, fontSize, lineHeight: Math.round(fontSize * factor), height: Math.round(lines.length * fontSize * factor) };
}

function paintCaptionLine(ctx: Ctx, line: Word[], x: number, y: number, fontSize: number, accent: string, onPhoto = false) {
  ctx.save();
  ctx.font = `800 ${fontSize}px ${FONT_STACK}`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  if (onPhoto) { // text laid over a photo (the news card): a soft shadow keeps it readable on any picture
    ctx.shadowColor = 'rgba(0, 0, 0, 0.55)';
    ctx.shadowBlur = Math.round(fontSize * 0.25);
    ctx.shadowOffsetY = Math.round(fontSize * 0.04);
  }
  const space = ctx.measureText(' ').width;
  let cx = x;
  for (const word of line) {
    ctx.fillStyle = word.key ? accent : '#ffffff';
    ctx.fillText(word.text, cx, y);
    cx += ctx.measureText(word.text).width + space;
  }
  ctx.restore();
}

type Beat = { label: string; text: string };

// A beat may carry a section label: "[WHY IT MATTERS] faster data for millions".
function parseBeat(raw: string): Beat {
  const match = raw.match(/^\s*\[([^\]]{1,28})\]\s*(.+)$/);
  if (match) {
    return { label: match[1].trim().toUpperCase(), text: match[2].trim() };
  }
  return { label: '', text: raw.trim() };
}

// ---- story beats -------------------------------------------------------------------------------

// The readable band of the frame: under the logo, above the platform's caption / buttons, inside the
// side crop. Reels guidance keeps captions within ~20-70% from the top (the page name and post text
// cover the rest); the band ends at 72.5%, so the live caption's pill ends just under 71%. It used to
// end at 68%, leaving the caption hard under the heading and the bottom third empty (owner, Dec 24).
function safeZone(width: number, height: number) {
  const tall = isTall(width, height);
  const bug = logoRect(width, height);
  return {
    top: bug.y + bug.h + Math.round(tall ? height * 0.028 : width * 0.035),
    bottom: tall ? height - Math.round(height * 0.275) : height - Math.round(width * 0.07),
    side: Math.round(width * 0.08),
  };
}

function drawChipRow(ctx: Ctx, label: string, index: number, count: number, x: number, y: number, rowH: number, width: number, accent: string): Rect[] {
  const rects: Rect[] = [];
  if (label) {
    const font = Math.round(rowH * 0.47);
    ctx.font = `800 ${font}px ${FONT_STACK}`;
    ctx.letterSpacing = `${Math.round(font * 0.14)}px`;
    const textW = ctx.measureText(label).width;
    const padX = Math.round(rowH * 0.48);
    const chipW = Math.round(textW + padX * 2);
    roundRect(ctx, x, y, chipW, rowH, rowH / 2);
    ctx.fillStyle = accent;
    ctx.fill();
    ctx.fillStyle = '#0b0b0b';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, x + padX, y + rowH / 2 + 1);
    ctx.letterSpacing = '0px';
    rects.push({ x, y, w: chipW, h: rowH });
  }
  // Progress dashes, right-aligned: where this beat sits in the story.
  if (count > 1) {
    const dashH = Math.max(6, Math.round(width * 0.0075));
    const dash = Math.round(width * 0.03);
    const current = Math.round(dash * 1.9);
    const gap = Math.round(width * 0.011);
    const total = dash * (count - 1) + current + gap * (count - 1);
    let dx = width - x - total;
    const dy = Math.round(y + (rowH - dashH) / 2);
    for (let i = 0; i < count; i += 1) {
      const w = i === index ? current : dash;
      roundRect(ctx, dx, dy, w, dashH, dashH / 2);
      ctx.fillStyle = i <= index ? accent : 'rgba(255, 255, 255, 0.28)';
      ctx.globalAlpha = i < index ? 0.55 : 1;
      ctx.fill();
      ctx.globalAlpha = 1;
      dx += w + gap;
    }
    rects.push({ x: width - x - total, y: dy, w: total, h: dashH });
  }
  return rects;
}

function drawBackdropGlow(ctx: Ctx, width: number, height: number, strength: number) {
  const glow = ctx.createRadialGradient(width * 0.5, height * 0.3, 0, width * 0.5, height * 0.3, width * 0.8);
  glow.addColorStop(0, `rgba(243, 196, 87, ${strength})`);
  glow.addColorStop(1, 'rgba(243, 196, 87, 0)');
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, width, height);
  const fade = ctx.createLinearGradient(0, height * 0.55, 0, height);
  fade.addColorStop(0, 'rgba(6, 6, 6, 0)');
  fade.addColorStop(1, 'rgba(6, 6, 6, 0.7)');
  ctx.fillStyle = fade;
  ctx.fillRect(0, height * 0.55, width, height * 0.45);
}

function renderBeat(options: CardOptions, beat: Beat, index: number, count: number, media: BeatMedia | BeatReuse, width: number, height: number, allowMainPhoto = true): VideoScene {
  const reuse = isBeatReuse(media) ? media : null;
  const clip = reuse ? reuse.clip : isBeatClip(media) ? media : null;
  const photo = reuse ? reuse.photo : clip ? null : (media as HTMLImageElement | null) ?? (allowMainPhoto ? options.photo : null);
  const effect = reuse ? { effect: reuse.reuse, second: reuse.second, focus: reuse.focus } : {};
  // A text slide still gets the main photo as its blurred backdrop, so it doesn't look empty.
  const backdrop = clip ? null : photo ?? options.photo;
  const source = clip ? clip.video : photo;
  const fullZone = safeZone(width, height);
  const tall = isTall(width, height);
  const innerW = width - fullZone.side * 2;
  // The bottom of the readable band is kept for live subtitles (most people watch with the sound off).
  const subH = Math.round(width * (tall ? 0.16 : 0.12));
  // A clear gap between the heading and the live caption, so the two don't read as one block.
  const subGap = Math.round(width * (tall ? 0.06 : 0.025));
  const zone = { ...fullZone, bottom: fullZone.bottom - subH - subGap };
  const subRect: Rect = { x: fullZone.side, y: fullZone.bottom - subH, w: innerW, h: subH };
  const zoneH = zone.bottom - zone.top;

  const overlay = makeCanvas(width, height);
  const octx = overlay.getContext('2d') as Ctx;

  const rowH = Math.round(width * 0.054);
  const gapRow = Math.round(tall ? height * 0.018 : width * 0.03);
  const gapFrame = Math.round(tall ? height * 0.026 : width * 0.04);
  const minFrameH = source ? Math.round(innerW * 0.5) : 0;
  const mediaAspect = (() => {
    if (!source) return 0.5625;
    const size = mediaSize(source);
    return size.w > 0 && size.h > 0 ? size.h / size.w : 0.5625;
  })();
  // A slide with no photo / footage is a text slide whatever the video's layout.
  const layout = source ? options.beatLayout ?? 'framed' : 'framed';
  // 'full': the media covers the top of the slide edge to edge (at most 5:4 tall, so a landscape
  // photo keeps most of its width); the text sits over its faded lower part, above the subtitles.
  const fullH = layout === 'full'
    ? Math.round(Math.min(height * (tall ? 0.56 : 0.62), Math.max(width * 0.8, width * Math.min(1.25, mediaAspect))))
    : 0;
  const fullTextTop = Math.max(zone.top, Math.round(fullH * 0.78));
  // 'framed' is a news card: the photo / footage fills the whole band in a rounded frame, with the label
  // row and the heading over a dark shade at its foot (a TV lower third) and the live caption under the
  // card. It used to be a short strip with the text below it, a quarter of the screen (owner, Dec 24:
  // "improve on how the cards show the videos").
  const card = Boolean(source) && layout === 'framed';
  const cardPad = Math.round(width * 0.045);

  const fit = fitCaption(octx, beat.text, {
    maxWidth: card ? innerW - cardPad * 2 : innerW,
    maxHeight: layout === 'full'
      ? zone.bottom - fullTextTop - rowH - gapRow
      : card
        ? Math.round(zoneH * 0.45) - rowH - gapRow   // the text keeps to the lower part of the card
        : (source ? zoneH - minFrameH - gapFrame : zoneH) - rowH - gapRow,
    baseFont: Math.round(width * (layout === 'full' ? 0.08 : card ? 0.07 : source ? 0.074 : 0.092)),
    minFont: Math.round(width * 0.046),
    maxLines: card ? 3 : source ? 4 : 5,
  });
  const textBlock = rowH + gapRow + fit.height;

  let frame: MediaFrame | undefined;
  let rowY: number;
  let rowX = zone.side;
  if (source && layout === 'full') {
    rowY = Math.max(fullTextTop, zone.bottom - textBlock);
    // The media reaches down behind the label row, so its faded foot meets the text with no dark gap.
    const reach = Math.round(Math.min(height * (tall ? 0.62 : 0.66), Math.max(fullH, rowY + rowH + gapRow)));
    frame = { x: 0, y: 0, w: width, h: reach, r: 0, photo, clip, fade: true, clear: rowY / reach, ...effect };
  } else if (card) {
    rowX = zone.side + cardPad;
    rowY = zone.bottom - cardPad - textBlock;
    // The shade starts a little above the label row and is darkest behind the heading.
    const shade = Math.max(0.2, (rowY - zone.top - zoneH * 0.16) / zoneH);
    frame = { x: zone.side, y: zone.top, w: innerW, h: zoneH, r: Math.round(width * 0.032), photo, clip, shade, clear: (rowY - zone.top) / zoneH, ...effect };
  } else if (source) {
    // 'stacked': text first, the framed photo / footage under it.
    const want = innerW * Math.max(0.5625, Math.min(1, mediaAspect)); // 16:9 … 1:1, never a tall sliver
    const frameH = Math.round(Math.max(minFrameH, Math.min(want, zoneH - gapFrame - textBlock)));
    const group = frameH + gapFrame + textBlock;
    const top = Math.round(zone.top + Math.max(0, zoneH - group) * 0.4);
    frame = { x: zone.side, y: top + textBlock + gapFrame, w: innerW, h: frameH, r: Math.round(width * 0.032), photo, clip, ...effect };
    rowY = top;
  } else {
    rowY = Math.round(zone.top + Math.max(0, zoneH - textBlock) * 0.42);
  }

  // Text layer: chip row, then the caption lines — each its own piece so they slide in in turn.
  const pieces: ScenePiece[] = [];
  const rowRects = drawChipRow(octx, beat.label, index, count, rowX, rowY, rowH, width, options.accent);
  rowRects.forEach((r) => pieces.push({ ...r, delayMs: 0 }));
  const firstLine = rowY + rowH + gapRow;
  fit.lines.forEach((line, i) => {
    const y = firstLine + i * fit.lineHeight;
    paintCaptionLine(octx, line, rowX, y, fit.fontSize, options.accent, card);
    const pad = Math.round(fit.fontSize * 0.08);
    pieces.push({ x: 0, y: y - pad, w: width, h: fit.lineHeight, delayMs: STAGGER_MS * (i + 1) });
  });
  // No credit tag on the footage (owner, Dec 21: "illustrative footage, Pexels or any other needs to be
  // removed"). Pexels and public-domain footage need no credit; a licence that does (CC BY on Commons)
  // is credited in the post text instead (news_run.add_footage_credits, Deep Dive _credits.json).

  // Backdrop: the beat's own photo, blurred and darkened (clips get the same treatment live, per
  // frame — so this layer is only the tint), plus a soft shadow under the frame.
  const bitmap = makeCanvas(width, height);
  const bctx = bitmap.getContext('2d') as Ctx;
  if (frame?.fade) {
    // Edge-to-edge media fades into a plain dark slide (a blurred copy under it would show a seam).
    bctx.fillStyle = BG;
    bctx.fillRect(0, 0, width, height);
    drawBackdropGlow(bctx, width, height, 0.1);
  } else if (!clip) {
    bctx.fillStyle = BG;
    bctx.fillRect(0, 0, width, height);
    if (backdrop) drawBlurredCover(bctx, backdrop, width, height);
  }
  if (!frame?.fade) {
    bctx.fillStyle = source || backdrop ? 'rgba(6, 6, 6, 0.72)' : 'rgba(6, 6, 6, 0)';
    bctx.fillRect(0, 0, width, height);
    drawBackdropGlow(bctx, width, height, source ? 0.08 : 0.12);
  }
  if (frame && !frame.fade) {
    bctx.save();
    bctx.shadowColor = 'rgba(0, 0, 0, 0.6)';
    bctx.shadowBlur = Math.round(width * 0.05);
    bctx.shadowOffsetY = Math.round(width * 0.014);
    roundRect(bctx, frame.x, frame.y, frame.w, frame.h, frame.r);
    bctx.fillStyle = '#000000';
    bctx.fill();
    bctx.restore();
  }

  const kind: SceneKind = clip ? 'beat-clip' : photo ? 'beat-photo' : 'beat-brand';
  return { bitmap, durationMs: 3200, kind, clip: clip ?? undefined, frame, overlay, pieces, subRect };
}

// ---- live subtitles ------------------------------------------------------------------------------

// Words a caption group shouldn't end on ("HE BECAME A", "OF DOLLARS AND"): they lean on the next word.
const LEANING = new Set(['a', 'an', 'the', 'of', 'to', 'in', 'on', 'at', 'for', 'and', 'or', 'but', 'nor', 'with',
  'from', 'by', 'as', 'into', 'onto', 'over', 'under', 'about', 'after', 'before', 'than', 'like', 'his', 'her',
  'its', 'their', 'our', 'your', 'my', 'this', 'that', 'these', 'those', 'is', 'was', 'are', 'were', 'be', 'been',
  'has', 'have', 'had', 'will', 'would', 'can', 'could', 'not', 'no', 'very', 'more', 'most', 'mr', 'mrs', 'dr',
  'when', 'while', 'where', 'if', 'because', 'who', 'which']);
const leans = (word: string) => LEANING.has(word.toLowerCase().replace(/[^a-z]/g, ''));

// An amount stays in one caption ("OVER ABOUT 3.17" / "MILLION CEDIS" split one): a number belongs with the word
// after it, and so does its "million". A year stands alone.
const SIZE = '(?:^|\\s)(?:hundred|thousand|million|billion|trillion)';
const SIZE_WORD = new RegExp(`${SIZE}$`, 'i');
const SIZE_NEXT = new RegExp(`${SIZE}[.!?;:,]?$`, 'i');
const belongs = (word: string, next: string) => SIZE_NEXT.test(next) || SIZE_WORD.test(word) || (/\d$/.test(word) && !/^(19|20)\d\d$/.test(word));

// A whole phrase on two lines; a comma only ends it once it is long enough to stand alone.
const PHRASE_GROUPS = { most: 7, chars: 36, comma: 4 };

/** Groups of up to 3 words (and ~22 characters), 4 when the last one ends the phrase or an amount: one group on screen at a time. */
export function subtitleChunks(words: string[], { most, chars: maxChars, comma } = { most: 3, chars: 22, comma: 1 }): number[][] {
  const chunks: number[][] = [];
  let current: number[] = [];
  let chars = 0;
  words.forEach((word, i) => {
    // A phrase may run a little over rather than leave its last word alone on the screen ("THE GULF / WAR,").
    const lastWord = /[.!?;:,]$/.test(word) && chars + word.length <= maxChars + (comma > 1 ? 10 : 4);
    const amount = i > 0 && belongs(words[i - 1], word) && current.length <= most && chars + word.length <= maxChars + 4;
    if (current.length && !lastWord && !amount && (current.length >= most || chars + word.length > maxChars)) {
      // An amount that doesn't fit goes to the next group whole, and so does a trailing "a" / "of" / "and":
      // each group reads as a phrase.
      const carry: number[] = [];
      const last = () => words[current[current.length - 1]];
      while (current.length > 1 && belongs(last(), words[i - carry.length])) carry.unshift(current.pop() as number);
      if (carry.length && belongs(last(), words[i - carry.length])) current.push(...carry.splice(0)); // longer than a caption: it has to break
      else if (!carry.length) while (current.length > 1 && carry.length < 2 && leans(last())) carry.unshift(current.pop() as number);
      chunks.push(current);
      current = carry;
      chars = carry.reduce((n, k) => n + words[k].length + 1, 0);
    }
    current.push(i);
    chars += word.length + 1;
    if (/[.!?;:]$/.test(word) || (word.endsWith(',') && current.length >= comma)) {   // a pause ends the group
      chunks.push(current);
      current = [];
      chars = 0;
    }
  });
  if (current.length) chunks.push(current);
  return chunks;
}

/** Which word is being spoken `localMs` into the slide: the last one that has started. */
export function wordAt(starts: number[], localMs: number) {
  let current = 0;
  for (let i = 0; i < starts.length; i += 1) {
    if (starts[i] <= localMs) current = i;
    else break;
  }
  return current;
}

const CAPTION_LEAST_MS = 450; // a caption gone sooner only flashes by
const CAPTION_GAP = 0.36; // space between the words of a caption, in letter sizes: the font's own ran capitals together

/** Start times moved just enough for each caption to stay `least` ms: half of what it lacks comes from the one
 *  before when that has time to spare, the rest from the one after. The Deep Dives do the same (spaced()). */
export function spacedStarts(starts: number[], least: number): number[] {
  const out: number[] = [];
  starts.forEach((t) => out.push(Math.max(out.length ? out[out.length - 1] : 0, t)));
  for (let i = 0; i < out.length - 1; i += 1) {
    const lack = least - (out[i + 1] - out[i]);
    if (lack > 0) {
      const spare = out[i] - (i ? out[i - 1] + least : 0);
      out[i] -= Math.max(0, Math.min(lack / 2, spare));
      out[i + 1] = out[i] + least;
    }
  }
  return out;
}

/** Start times (ms) for words when the voice gave none: spread over the slide by each word's weight. */
export function estimatedStarts(weights: number[], durationMs: number) {
  const lead = 120;
  const tail = Math.min(500, durationMs * 0.08);
  const span = Math.max(1, durationMs - lead - tail);
  const total = weights.reduce((a, b) => a + b, 0) || 1;
  let acc = 0;
  return weights.map((w) => {
    const start = Math.round(lead + (span * acc) / total);
    acc += w;
    return start;
  });
}

/** How visible a slide's caption is while the next slide comes in (`a`: 0 to 1). It holds until its own slide is over
 *  when the next caption takes the same place, and goes with its slide when that place gets something else. */
export function captionAlpha(now: Pick<VideoScene, 'subRect'>, next: Pick<VideoScene, 'subRect' | 'subtitle'> | null, a: number) {
  if (!next) return 1;
  const samePlace = Boolean(next.subtitle?.words.length && next.subRect && now.subRect && Math.abs(next.subRect.y - now.subRect.y) < 2);
  return samePlace ? 1 : 1 - a;
}

/** The live captions: the words being said, in one of three designs (CaptionLook). Drawn every frame inside
 *  the slide's reserved subtitle band. */
export function drawSubtitle(ctx: CanvasRenderingContext2D, scene: VideoScene, localMs: number, offsetX: number, accent: string) {
  const sub = scene.subtitle;
  const rect = scene.subRect;
  if (!sub || !rect || sub.words.length === 0) return;
  const look = scene.captionLook ?? 'panel';
  const chunks = subtitleChunks(sub.words, look === 'phrase' ? PHRASE_GROUPS : undefined);
  const chunk = chunks[wordAt(spacedStarts(chunks.map((group) => sub.starts[group[0]] ?? 0), CAPTION_LEAST_MS), localMs)];
  if (!chunk?.length) return;
  const said = Math.max(0, Math.min(chunk.length - 1, wordAt(sub.starts, localMs) - chunk[0]));
  const c = ctx as Ctx;
  c.save();
  c.textAlign = 'left';
  c.textBaseline = 'middle';
  if (look === 'phrase') drawPhraseWords(c, rect, chunk.map((i) => sub.words[i]), said, offsetX, accent);
  else if (look === 'pill') drawPillWords(c, rect, chunk.map((i) => sub.words[i].toUpperCase()), said, offsetX, accent);
  else drawPanelWords(c, rect, chunk.map((i) => sub.words[i].toUpperCase()), said, offsetX, accent);
  c.restore();
}

/** Bold capitals on a dark panel, the word being said in gold: the look of the page's best Reel so far. */
function drawPanelWords(c: Ctx, rect: Rect, words: string[], said: number, offsetX: number, accent: string) {
  let font = Math.round(rect.h * 0.4);
  const measure = () => {
    c.font = `800 ${font}px ${FONT_STACK}`;
    return words.reduce((w, word, i) => w + c.measureText(word).width + (i ? font * CAPTION_GAP : 0), 0);
  };
  let textW = measure();
  while (textW > rect.w * 0.9 && font > rect.h * 0.22) {
    font -= 2;
    textW = measure();
  }
  const padX = Math.round(font * 0.55);
  const pillH = Math.round(font * 1.55);
  const pillW = Math.min(rect.w, textW + padX * 2);
  const x = Math.round(rect.x + (rect.w - pillW) / 2) + offsetX;
  const y = Math.round(rect.y + (rect.h - pillH) / 2);
  roundRect(c, x, y, pillW, pillH, Math.round(pillH * 0.28));
  c.fillStyle = 'rgba(0, 0, 0, 0.66)';
  c.fill();
  c.textAlign = 'left';
  c.textBaseline = 'middle';
  let wx = x + (pillW - textW) / 2;
  const space = font * CAPTION_GAP;
  words.forEach((word, k) => {
    c.fillStyle = k === said ? accent : '#ffffff';
    c.fillText(word, wx, y + pillH / 2 + font * 0.04);
    wx += c.measureText(word).width + space;
  });
}

/** Words over a picture need an edge of their own: white on a bright photo disappeared without one. */
function edgedText(c: Ctx, text: string, x: number, y: number, font: number, fill: string) {
  c.lineJoin = 'round';
  c.lineWidth = Math.max(3, font * 0.15);
  c.strokeStyle = 'rgba(12, 12, 12, 0.85)';
  c.strokeText(text, x, y);
  c.fillStyle = fill;
  c.fillText(text, x, y);
}

/** Bold white capitals, the word being said in black on a gold box. */
function drawPillWords(c: Ctx, rect: Rect, words: string[], said: number, offsetX: number, accent: string) {
  let font = Math.round(rect.h * 0.42);
  let widths: number[] = [];
  const measure = () => {
    c.font = `800 ${font}px ${FONT_STACK}`;
    widths = words.map((word) => c.measureText(word).width);
    return widths.reduce((a, b) => a + b, 0) + font * 0.42 * (words.length - 1); // wide gaps: the box needs room
  };
  let textW = measure();
  while (textW > rect.w * 0.92 && font > rect.h * 0.22) {
    font -= 2;
    textW = measure();
  }
  const middle = rect.y + rect.h / 2;
  const baseline = middle + font * 0.04;
  let x = rect.x + (rect.w - textW) / 2 + offsetX;
  words.forEach((word, k) => {
    if (k === said) {
      const pad = font * 0.2;
      const boxH = font * 1.32;
      roundRect(c, x - pad, middle - boxH / 2, widths[k] + pad * 2, boxH, font * 0.26);
      c.fillStyle = accent;
      c.fill();
      c.fillStyle = '#141414';
      c.fillText(word, x, baseline);
    } else {
      edgedText(c, word, x, baseline, font, '#ffffff');
    }
    x += widths[k] + font * 0.42;
  });
}

/** Where a phrase breaks into two lines: as even as possible. One line when it is short. */
export function phraseBreak(widths: number[], space: number, maxW: number): number {
  const width = (from: number, to: number) => widths.slice(from, to).reduce((a, b) => a + b, 0) + space * Math.max(0, to - from - 1);
  if (width(0, widths.length) <= maxW * 0.75) return widths.length;
  let best = 1;
  for (let i = 1; i < widths.length; i += 1) {
    if (Math.max(width(0, i), width(i, widths.length)) < Math.max(width(0, best), width(best, widths.length))) best = i;
  }
  return best;
}

/** A whole phrase on two lines: said words white, the word being said gold, the rest dimmer until its turn. */
function drawPhraseWords(c: Ctx, rect: Rect, words: string[], said: number, offsetX: number, accent: string) {
  const maxW = rect.w * 0.96;
  let font = Math.round(rect.h * 0.37);
  let widths: number[] = [];
  let space = 0;
  let split = words.length;
  const widest = () => {
    c.font = `800 ${font}px ${FONT_STACK}`;
    widths = words.map((word) => c.measureText(word).width);
    space = c.measureText(' ').width;
    split = phraseBreak(widths, space, maxW);
    const line = (from: number, to: number) => widths.slice(from, to).reduce((a, b) => a + b, 0) + space * Math.max(0, to - from - 1);
    return Math.max(line(0, split), line(split, words.length));
  };
  while (widest() > maxW && font > rect.h * 0.2) font -= 2;
  const lines = split < words.length ? [[0, split], [split, words.length]] : [[0, words.length]];
  const lineH = font * 1.3;
  const middle = rect.y + rect.h / 2;
  // A soft dark band behind the words only: the picture stays visible.
  const reach = (lineH * lines.length) / 2 + font * 0.8;
  const band = c.createLinearGradient(0, middle - reach, 0, middle + reach);
  band.addColorStop(0, 'rgba(0, 0, 0, 0)');
  band.addColorStop(0.3, 'rgba(0, 0, 0, 0.5)');
  band.addColorStop(0.7, 'rgba(0, 0, 0, 0.5)');
  band.addColorStop(1, 'rgba(0, 0, 0, 0)');
  c.fillStyle = band;
  c.fillRect(offsetX, middle - reach, c.canvas.width, reach * 2);
  lines.forEach(([from, to], row) => {
    const lineW = widths.slice(from, to).reduce((a, b) => a + b, 0) + space * (to - from - 1);
    let x = rect.x + (rect.w - lineW) / 2 + offsetX;
    const y = middle + (row - (lines.length - 1) / 2) * lineH + font * 0.04;
    for (let k = from; k < to; k += 1) {
      edgedText(c, words[k], x, y, font, k === said ? accent : k < said ? '#ffffff' : '#a9a9a9');
      x += widths[k] + space;
    }
  });
}

/** Draw `source` to cover the box, `mul` times larger than a plain cover, placed by anchor (0 = left/top). */
function drawCovered(ctx: CanvasRenderingContext2D, source: HTMLImageElement | HTMLVideoElement, x: number, y: number, w: number, h: number, mul: number, anchorX: number, anchorY: number, clear = 1) {
  const { w: sw, h: sh } = mediaSize(source);
  if (!sw || !sh) return;
  const scale = Math.max(w / sw, h / sh) * mul;
  const dw = sw * scale;
  const dh = sh * scale;
  const cut = cutFor(source, { w: sw, h: sh }, { w, h }, mul, { x: anchorX, y: anchorY }, clear);
  ctx.drawImage(source, x + (w - dw) * cut.x, y + (h - dh) * cut.y, dw, dh);
}

const easeInOutSine = (t: number) => 0.5 - Math.cos(Math.PI * t) / 2;

/** The beat's photo / clip inside its frame, with a slow push-in or its reuse effect (p = 0…1 through the scene). */
export function drawMediaFrame(ctx: CanvasRenderingContext2D, frame: MediaFrame, p: number, zoom: number, offsetX: number, punch = 0) {
  const source = frame.clip ? frame.clip.video : frame.photo;
  if (!source) return;
  const { w: sw, h: sh } = mediaSize(source);
  if (!sw || !sh) return;
  const x = frame.x + offsetX;
  const ease = easeOutCubic(clamp01(p));
  ctx.save();
  roundRect(ctx as Ctx, x, frame.y, frame.w, frame.h, frame.r);
  ctx.clip();
  // Photos anchor toward the top (faces); footage stays centred.
  const anchorY = frame.clip ? 0.5 : topAnchor(sw, sh);
  if (frame.effect === 'split' && frame.second) {
    // Two of the story's pictures side by side, sliding in from opposite sides, then drifting.
    const gap = Math.max(4, Math.round(frame.w * 0.012));
    const half = (frame.w - gap) / 2;
    const enter = easeOutCubic(clamp01(p / 0.12));
    ctx.fillStyle = '#0b0b0b';
    ctx.fillRect(x, frame.y, frame.w, frame.h);
    ctx.save();
    ctx.beginPath();
    ctx.rect(x, frame.y, half, frame.h);
    ctx.clip();
    drawCovered(ctx, source, x - (1 - enter) * half * 0.3, frame.y, half, frame.h, 1.04 + zoom * 1.2 * ease, 0.5, anchorY, frame.clear);
    ctx.restore();
    ctx.save();
    ctx.beginPath();
    ctx.rect(x + half + gap, frame.y, half, frame.h);
    ctx.clip();
    drawCovered(ctx, frame.second, x + half + gap + (1 - enter) * half * 0.3, frame.y, half, frame.h, 1.04 + zoom * 1.2 * (1 - ease), 0.5, topAnchor(frame.second.width, frame.second.height), frame.clear);
    ctx.restore();
  } else if (frame.effect === 'detail') {
    // A tight crop of another part of the picture, pushing in.
    drawCovered(ctx, source, x, frame.y, frame.w, frame.h, 1.7 * (1 + zoom * 1.2 * ease), frame.focus ?? 0.5, anchorY, frame.clear);
  } else if (frame.effect === 'pan') {
    // A slow pan across the picture, from one side to the other.
    const from = frame.focus ?? 0.25;
    drawCovered(ctx, source, x, frame.y, frame.w, frame.h, 1.4, from + (1 - 2 * from) * easeInOutSine(clamp01(p)), anchorY, frame.clear);
  } else {
    drawCovered(ctx, source, x, frame.y, frame.w, frame.h, 1 + zoom * 1.6 * ease + punch, 0.5, anchorY, frame.clear);
  }
  if (frame.shade !== undefined) {
    // The news card's shade: clear at the top, darkest behind the label row and heading at its foot.
    const from = frame.h * frame.shade;
    const shade = ctx.createLinearGradient(0, frame.y + from, 0, frame.y + frame.h);
    shade.addColorStop(0, 'rgba(0, 0, 0, 0)');
    shade.addColorStop(0.45, 'rgba(0, 0, 0, 0.58)');
    shade.addColorStop(1, 'rgba(0, 0, 0, 0.86)');
    ctx.fillStyle = shade;
    ctx.fillRect(x, frame.y + from, frame.w, frame.h - from + 1);
  }
  if (frame.fade) {
    const from = frame.h * 0.58;
    const fade = ctx.createLinearGradient(0, frame.y + from, 0, frame.y + frame.h);
    fade.addColorStop(0, 'rgba(6, 6, 6, 0)');
    fade.addColorStop(1, 'rgba(6, 6, 6, 1)');
    ctx.fillStyle = fade;
    ctx.fillRect(x, frame.y + from, frame.w, frame.h - from + 1);
  }
  ctx.restore();
  if (frame.r === 0) return; // edge to edge: no outline
  roundRect(ctx as Ctx, x, frame.y, frame.w, frame.h, frame.r);
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.16)';
  ctx.lineWidth = 2;
  ctx.stroke();
}

/** A beat's text layer: pieces slide up and fade in one after another, then it holds. */
export function drawOverlay(ctx: CanvasRenderingContext2D, scene: VideoScene, height: number, localMs: number, offsetX: number) {
  const overlay = scene.overlay;
  if (!overlay) return;
  const pieces = scene.pieces ?? [];
  const end = pieces.reduce((max, piece) => Math.max(max, piece.delayMs), 0) + ENTRANCE_MS;
  if (pieces.length === 0 || localMs >= end) {
    ctx.drawImage(overlay, offsetX, 0);
    return;
  }
  for (const piece of pieces) {
    const t = clamp01((localMs - piece.delayMs) / ENTRANCE_MS);
    if (t <= 0) continue;
    const a = easeOutCubic(t);
    const w = Math.min(piece.w, overlay.width - piece.x);
    const h = Math.min(piece.h, overlay.height - piece.y);
    if (w <= 0 || h <= 0) continue;
    ctx.save();
    ctx.globalAlpha *= a;
    ctx.drawImage(overlay, piece.x, piece.y, w, h, piece.x + offsetX, piece.y + (1 - a) * height * 0.024, w, h);
    ctx.restore();
  }
}

// ---- closing card ------------------------------------------------------------------------------

function wrapLines(ctx: Ctx, text: string, maxWidth: number) {
  const lines: string[] = [];
  let line = '';
  for (const word of text.split(/\s+/).filter(Boolean)) {
    const next = line ? `${line} ${word}` : word;
    if (line && ctx.measureText(next).width > maxWidth) {
      lines.push(line);
      line = word;
    } else {
      line = next;
    }
  }
  if (line) lines.push(line);
  return lines;
}

/** The question part of the spoken close ("Should Ghana ...? Tell us in the comments." -> the question). */
export function closeQuestion(close?: string) {
  const text = (close ?? '').trim();
  const question = text.match(/^[^?]*\?/)?.[0]?.trim();
  return question || text;
}

// Closing card: the comment question (what the voice just asked) with Comment · Share · Follow, then
// the brand mark + follow call + source line. (The fixed logo fades out here, so this big mark is
// still the only one on screen.)
function renderCta(options: CardOptions, width: number, height: number, close?: string) {
  const bitmap = makeCanvas(width, height);
  const back = bitmap.getContext('2d') as Ctx;
  back.fillStyle = BG;
  back.fillRect(0, 0, width, height);
  // The story's photo, blurred and darkened, behind the question (owner, Dec 25: pictures "in every
  // card or area"; the closing slide was plain black). Dark enough that the question reads first.
  if (options.photo) {
    drawBlurredCover(back, options.photo, width, height);
    back.fillStyle = 'rgba(6, 6, 6, 0.76)';
    back.fillRect(0, 0, width, height);
  }
  const glow = back.createRadialGradient(width * 0.5, height * 0.42, 0, width * 0.5, height * 0.42, width * 0.7);
  glow.addColorStop(0, 'rgba(243, 196, 87, 0.1)');
  glow.addColorStop(1, 'rgba(243, 196, 87, 0)');
  back.fillStyle = glow;
  back.fillRect(0, 0, width, height);

  const words = makeCanvas(width, height);
  const ctx = words.getContext('2d') as Ctx;
  const tall = isTall(width, height);
  const ask = closeQuestion(close);
  ctx.textAlign = 'center';
  let y = Math.round(height * 0.28);
  if (ask) {
    y = Math.round(height * (tall ? 0.15 : 0.08));
    const chipFont = Math.round(width * 0.03);
    ctx.font = `800 ${chipFont}px ${FONT_STACK}`;
    const label = 'YOUR VIEW';
    const chipW = ctx.measureText(label).width + chipFont * 1.6;
    const chipH = Math.round(chipFont * 1.9);
    roundRect(ctx, (width - chipW) / 2, y, chipW, chipH, chipH / 2);
    ctx.fillStyle = options.accent;
    ctx.fill();
    ctx.fillStyle = '#111111';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, width / 2, y + chipH / 2 + 1);
    y += chipH + Math.round(height * 0.022);

    const maxW = width * 0.84;
    let font = Math.round(width * 0.07);
    ctx.font = `800 ${font}px ${FONT_STACK}`;
    let lines = wrapLines(ctx, ask, maxW);
    while (lines.length > 4 && font > width * 0.045) {
      font -= 2;
      ctx.font = `800 ${font}px ${FONT_STACK}`;
      lines = wrapLines(ctx, ask, maxW);
    }
    const lineH = Math.round(font * 1.2);
    ctx.fillStyle = '#ffffff';
    ctx.textBaseline = 'top';
    lines.slice(0, 5).forEach((line, i) => ctx.fillText(line, width / 2, y + i * lineH, maxW));
    y += Math.min(lines.length, 5) * lineH + Math.round(height * 0.024);

    const actFont = Math.round(width * 0.034);
    ctx.font = `800 ${actFont}px ${FONT_STACK}`;
    ctx.fillStyle = options.accent;
    ctx.fillText('COMMENT  ·  SHARE  ·  FOLLOW', width / 2, y);
    y += actFont + Math.round(height * (tall ? 0.05 : 0.035));
  }

  const size = Math.round(width * (ask ? 0.15 : 0.2));
  const bx = (width - size) / 2;
  drawLogoMark(ctx, bx, y, size, options.logo, 'rgba(255, 255, 255, 0.05)', Math.max(3, Math.round(width * 0.005)));

  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  ctx.fillStyle = '#ffffff';
  const followFont = Math.round(width * (ask ? 0.064 : 0.072));
  ctx.font = `800 ${followFont}px ${FONT_STACK}`;
  const followY = y + size + Math.round(height * 0.025);
  ctx.fillText('Follow GreaterNews', width / 2, followY);

  ctx.fillStyle = options.accent;
  const tagFont = Math.round(width * 0.045);
  ctx.font = `700 ${tagFont}px ${FONT_STACK}`;
  const tagY = followY + Math.round(followFont * 1.35);
  ctx.fillText('News You Can Trust', width / 2, tagY);

  const source = options.footer.trim();
  if (source) {
    ctx.fillStyle = 'rgba(255, 255, 255, 0.5)';
    ctx.font = `500 ${Math.round(width * 0.024)}px ${FONT_STACK}`;
    const base = tall ? height - Math.round(height * 0.36) : height - Math.round(height * 0.08);
    ctx.fillText(source.length > 70 ? `${source.slice(0, 69)}…` : source, width / 2, Math.max(base, tagY + tagFont + Math.round(height * 0.04)));
  }
  return { bitmap, words };
}

// Opening card captions (only when the voice opens with a hook rather than reading the headline):
// over the lower part of the card's photo, where no card text is. Templates whose photo is short, or a
// card nudged so its photo shrinks, get none.
function heroSubRect(options: CardOptions, width: number, height: number): Rect | undefined {
  if (!isTall(width, height) || options.template === 'recap' || options.template === 'post') return undefined;
  if ((options.headlineShift ?? 0) > 0.2) return undefined;
  const side = safeZone(width, height).side;
  const subH = Math.round(width * 0.16);
  return { x: side, y: Math.round(height * 0.36 - subH / 2), w: width - side * 2, h: subH };
}

// Build the full scene list. No beats → a single hero scene.
// beatPhotos supplies a per-beat image OR news clip (index-aligned to the beats); each beat falls
// back to the card's main photo, then to the brand background, so a partial list still works.
export function buildScenes(options: CardOptions, beats: string[], beatPhotos: BeatMedia[] = [], close?: string, heroCaptions = false, openerClip: BeatClip | null = null): VideoScene[] {
  const { width, height } = formatSizes[options.format];
  const hero = makeCanvas(width, height);
  const heroOptions = { ...options, brandMarks: false }; // the video's one logo is drawn on top
  drawCard(hero, heroOptions);
  const opener: Opener | undefined = options.photo ? { options: heroOptions, clip: openerClip } : undefined;

  const clean = beats.map((beat) => beat.trim()).filter(Boolean).slice(0, 6);
  if (clean.length === 0) {
    return [{ bitmap: hero, durationMs: 7000, kind: 'hero', opener, captionLook: options.captionLook, subRect: heroCaptions ? heroSubRect(options, width, height) : undefined }];
  }

  const scenes: VideoScene[] = [{ bitmap: hero, durationMs: 3500, kind: 'hero', opener, subRect: heroCaptions ? heroSubRect(options, width, height) : undefined }];
  // A beat with no media of its own may show the card's main photo ONCE; after that it shows the story's
  // pictures again with an effect (planBeats), and is text only when the video has no picture at all.
  // (Before Dec 2026 every such beat re-used the main photo as it was, so one picture could fill four
  // slides; then they became text slides, which the owner didn't want either.)
  const plans = planBeats(beatPhotos, clean.length, options.photo ?? null);
  clean.map(parseBeat).forEach((beat, index) => {
    const plan = plans[index];
    const media = plan.kind === 'own' ? beatPhotos[index] ?? null : plan.kind === 'reuse' ? plan.reuse : null;
    scenes.push(renderBeat(options, beat, index, clean.length, media, width, height, plan.kind === 'main'));
  });
  scenes.push({ ...renderCta(options, width, height, close), durationMs: 2600, kind: 'cta' });
  return scenes.map((scene) => ({ ...scene, captionLook: options.captionLook }));
}
