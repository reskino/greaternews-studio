// Scene renderers for the multi-scene story video. Deliberately SELF-CONTAINED so the card /
// PNG rendering in cardEngine.ts stays untouched — the only thing reused from there is the
// public drawCard() (for the hero scene) and formatSizes. Beat/close slides are drawn here.
//
// One logo per video: the hero card is drawn WITHOUT its own marks (brandMarks: false) and a single
// GN mark sits fixed at the top centre for the whole clip (drawBrandBug, painted by videoExport.ts),
// clear of the notch and of the side crop tall phones apply to 9:16 video (~6% off each side).
//
// Story beats are built to be read: the beat's photo or news clip sharp in a rounded frame (a
// landscape news photo stretched to fill 9:16 turns into blur), a section chip + progress dashes,
// and the caption left-aligned with names and numbers in the accent colour. The text is its own
// layer so each line slides in after the scene appears.
import type { CardOptions } from './cardEngine';
import { drawCard, formatSizes, STORY_SAFE_TOP } from './cardEngine';
import { keyWordFlags } from './captionHighlight';

const FONT_STACK = "'Poppins', 'IBM Plex Sans', sans-serif";
const BG = '#060606';
/** How long a piece of a beat's text takes to slide in, and the gap between pieces. */
export const ENTRANCE_MS = 520;
const STAGGER_MS = 120;

type Ctx = CanvasRenderingContext2D & { letterSpacing?: string };

export type SceneKind = 'hero' | 'beat-photo' | 'beat-brand' | 'beat-clip' | 'cta';
/** Real news footage for a beat (see newsClips.ts): played inside the beat's media frame. */
export type BeatClip = { video: HTMLVideoElement; label: string; start: number; credit?: string; source?: 'news' }; // label: logs only, never drawn; source 'news' = licensed newsroom footage (scripts/news_footage.py)
export type BeatMedia = HTMLImageElement | BeatClip | null;
export type Rect = { x: number; y: number; w: number; h: number };
/** A region of a scene's text layer that animates in on its own (staggered entrance). */
export type ScenePiece = Rect & { delayMs: number };
/** The beat's photo / clip window: drawn every frame with a slow push-in. */
// fade: the 'full' layout's edge-to-edge media, whose lower part melts into the dark slide.
export type MediaFrame = Rect & { r: number; photo: HTMLImageElement | null; clip: BeatClip | null; fade?: boolean; shade?: number };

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
};

export function isBeatClip(media: BeatMedia | undefined): media is BeatClip {
  return !!media && typeof media === 'object' && 'video' in media;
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

// Top of the brand row: below the notch / app top bar on tall (9:16) frames.
function badgeTop(width: number, height: number) {
  return isTall(width, height) ? Math.round(height * STORY_SAFE_TOP) : Math.round(width * 0.055);
}

/** Where the video's single logo sits: top centre, below the notch, inside the side-crop margin. */
export function bugRect(width: number, height: number): Rect {
  const size = Math.round(width * (isTall(width, height) ? 0.1 : 0.085));
  return { x: Math.round((width - size) / 2), y: badgeTop(width, height), w: size, h: size };
}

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
  const r = bugRect(width, height);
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
  const bug = bugRect(width, height);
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

function renderBeat(options: CardOptions, beat: Beat, index: number, count: number, media: BeatMedia, width: number, height: number, allowMainPhoto = true): VideoScene {
  const clip = isBeatClip(media) ? media : null;
  const photo = clip ? null : (media as HTMLImageElement | null) ?? (allowMainPhoto ? options.photo : null);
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
  // A slide with no photo / footage is a text slide whatever the video's layout.
  const layout = source ? options.beatLayout ?? 'framed' : 'framed';
  const mediaAspect = (() => {
    if (!source) return 0.5625;
    const size = mediaSize(source);
    return size.w > 0 && size.h > 0 ? size.h / size.w : 0.5625;
  })();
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
    frame = { x: 0, y: 0, w: width, h: reach, r: 0, photo, clip, fade: true };
  } else if (card) {
    rowX = zone.side + cardPad;
    rowY = zone.bottom - cardPad - textBlock;
    // The shade starts a little above the label row and is darkest behind the heading.
    const shade = Math.max(0.2, (rowY - zone.top - zoneH * 0.16) / zoneH);
    frame = { x: zone.side, y: zone.top, w: innerW, h: zoneH, r: Math.round(width * 0.032), photo, clip, shade };
  } else if (source) {
    // 'stacked': text first, the framed photo / footage under it.
    const want = innerW * Math.max(0.5625, Math.min(1, mediaAspect)); // 16:9 … 1:1, never a tall sliver
    const frameH = Math.round(Math.max(minFrameH, Math.min(want, zoneH - gapFrame - textBlock)));
    const group = frameH + gapFrame + textBlock;
    const top = Math.round(zone.top + Math.max(0, zoneH - group) * 0.4);
    frame = { x: zone.side, y: top + textBlock + gapFrame, w: innerW, h: frameH, r: Math.round(width * 0.032), photo, clip };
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

/** Groups of up to 3 words (and ~22 characters): one group on screen at a time. */
// Words a caption group shouldn't end on ("HE BECAME A", "OF DOLLARS AND"): they lean on the next word.
const LEANING = new Set(['a', 'an', 'the', 'of', 'to', 'in', 'on', 'at', 'for', 'and', 'or', 'but', 'nor', 'with',
  'from', 'by', 'as', 'into', 'onto', 'over', 'under', 'about', 'after', 'before', 'than', 'like', 'his', 'her',
  'its', 'their', 'our', 'your', 'my', 'this', 'that', 'these', 'those', 'is', 'was', 'are', 'were', 'be', 'been',
  'has', 'have', 'had', 'will', 'would', 'can', 'could', 'not', 'no', 'very', 'more', 'most', 'mr', 'mrs', 'dr']);
const leans = (word: string) => LEANING.has(word.toLowerCase().replace(/[^a-z]/g, ''));

export function subtitleChunks(words: string[]): number[][] {
  const chunks: number[][] = [];
  let current: number[] = [];
  let chars = 0;
  words.forEach((word, i) => {
    if (current.length && (current.length >= 3 || chars + word.length > 22)) {
      // Carry a trailing "a" / "of" / "and" into the next group, so each group reads as a phrase.
      const carry: number[] = [];
      while (current.length > 1 && carry.length < 2 && leans(words[current[current.length - 1]])) carry.unshift(current.pop() as number);
      chunks.push(current);
      current = carry;
      chars = carry.reduce((n, k) => n + words[k].length + 1, 0);
    }
    current.push(i);
    chars += word.length + 1;
    if (/[.!?,;:]$/.test(word)) {   // a pause ends the group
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

/** Deep Dive-style captions: the current word group in bold capitals on a dark pill, the word being
 *  said in gold. Drawn every frame inside the slide's reserved subtitle band. */
export function drawSubtitle(ctx: CanvasRenderingContext2D, scene: VideoScene, localMs: number, offsetX: number, accent: string) {
  const sub = scene.subtitle;
  const rect = scene.subRect;
  if (!sub || !rect || sub.words.length === 0) return;
  const current = wordAt(sub.starts, localMs);
  const chunk = subtitleChunks(sub.words).find((c) => c.includes(current)) ?? [];
  if (chunk.length === 0) return;
  const words = chunk.map((i) => sub.words[i].toUpperCase());
  let font = Math.round(rect.h * 0.4);
  const c = ctx as Ctx;
  const measure = () => {
    c.font = `800 ${font}px ${FONT_STACK}`;
    return words.reduce((w, word, i) => w + c.measureText(word).width + (i ? c.measureText(' ').width : 0), 0);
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
  c.save();
  roundRect(c, x, y, pillW, pillH, Math.round(pillH * 0.28));
  c.fillStyle = 'rgba(0, 0, 0, 0.66)';
  c.fill();
  c.textAlign = 'left';
  c.textBaseline = 'middle';
  let wx = x + (pillW - textW) / 2;
  const space = c.measureText(' ').width;
  words.forEach((word, k) => {
    c.fillStyle = chunk[k] === current ? accent : '#ffffff';
    c.fillText(word, wx, y + pillH / 2 + font * 0.04);
    wx += c.measureText(word).width + space;
  });
  c.restore();
}

/** The beat's photo / clip inside its rounded frame, with a slow push-in (p = 0…1 through the scene). */
export function drawMediaFrame(ctx: CanvasRenderingContext2D, frame: MediaFrame, p: number, zoom: number, offsetX: number, punch = 0) {
  const source = frame.clip ? frame.clip.video : frame.photo;
  if (!source) return;
  const { w: sw, h: sh } = mediaSize(source);
  if (!sw || !sh) return;
  const scale = Math.max(frame.w / sw, frame.h / sh) * (1 + zoom * 1.6 * easeOutCubic(clamp01(p)) + punch);
  const dw = sw * scale;
  const dh = sh * scale;
  const x = frame.x + offsetX;
  ctx.save();
  roundRect(ctx as Ctx, x, frame.y, frame.w, frame.h, frame.r);
  ctx.clip();
  // Photos anchor toward the top (faces); footage stays centred.
  ctx.drawImage(source, x + (frame.w - dw) / 2, frame.y + (frame.h - dh) * (frame.clip ? 0.5 : 0.3), dw, dh);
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
  const canvas = makeCanvas(width, height);
  const ctx = canvas.getContext('2d') as Ctx;
  ctx.fillStyle = BG;
  ctx.fillRect(0, 0, width, height);
  const glow = ctx.createRadialGradient(width * 0.5, height * 0.42, 0, width * 0.5, height * 0.42, width * 0.7);
  glow.addColorStop(0, 'rgba(243, 196, 87, 0.1)');
  glow.addColorStop(1, 'rgba(243, 196, 87, 0)');
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, width, height);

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
  return canvas;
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
export function buildScenes(options: CardOptions, beats: string[], beatPhotos: BeatMedia[] = [], close?: string, heroCaptions = false): VideoScene[] {
  const { width, height } = formatSizes[options.format];
  const hero = makeCanvas(width, height);
  drawCard(hero, { ...options, brandMarks: false }); // the video's one logo is drawn on top

  const clean = beats.map((beat) => beat.trim()).filter(Boolean).slice(0, 6);
  if (clean.length === 0) {
    return [{ bitmap: hero, durationMs: 7000, kind: 'hero', subRect: heroCaptions ? heroSubRect(options, width, height) : undefined }];
  }

  const scenes: VideoScene[] = [{ bitmap: hero, durationMs: 3500, kind: 'hero', subRect: heroCaptions ? heroSubRect(options, width, height) : undefined }];
  // A beat with no media of its own may show the card's main photo ONCE; after that it is a text
  // slide over the blurred main photo. (Before Dec 2026 every such beat re-used the main photo, so
  // one picture could fill four slides of the same video.)
  let mainPhotoUsed = false;
  clean.map(parseBeat).forEach((beat, index) => {
    const own = beatPhotos[index] ?? null;
    const allowMain = !own && !mainPhotoUsed;
    if (allowMain) mainPhotoUsed = true;
    scenes.push(renderBeat(options, beat, index, clean.length, own, width, height, allowMain));
  });
  scenes.push({ bitmap: renderCta(options, width, height, close), durationMs: 2600, kind: 'cta' });
  return scenes;
}
