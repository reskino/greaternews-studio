import { cutFor } from './faceCrop';

export type CardFormat = 'portrait' | 'square' | 'story';
export type CardTemplate = 'headline' | 'quote' | 'update' | 'stat' | 'recap' | 'post';
export type ChipLabel = 'UPDATE' | 'DEVELOPING' | 'BREAKING';
// Owner, Dec 24: "different types of cards so we don't look one way, same as the video styling".
// classic = photo over a dark panel; immersive = the photo runs on, blurred, behind the text;
// band = a solid accent band under the photo carries the wordmark. Same text layout in all three.
export type CardStyle = 'classic' | 'immersive' | 'band';
// Video story slides: framed = photo in a rounded frame above the text; full = the photo / footage
// runs edge to edge across the top and fades into the text; stacked = text first, framed photo below.
export type BeatLayout = 'framed' | 'full' | 'stacked';
export const CARD_STYLES: CardStyle[] = ['classic', 'immersive', 'band'];
export const BEAT_LAYOUTS: BeatLayout[] = ['framed', 'full', 'stacked'];
/**
 * How a video's live captions look. The owner (Dec 26) wants them to take turns, so videos don't all look the
 * same: panel (white on a dark panel, the spoken word gold) and pill (a gold box on the spoken word) share
 * the videos, phrase (a whole phrase on two lines that lights up as it is said) comes now and then.
 */
export type CaptionLook = 'panel' | 'pill' | 'phrase';
export const CAPTION_LOOKS: CaptionLook[] = ['panel', 'pill', 'phrase'];

/** A picture (or the current frame of a clip) for the photo area, with a zoom about its upper middle. */
export type PhotoView = { source: CanvasImageSource; width: number; height: number; zoom: number; anchorY?: number }; // anchorY: 0 keeps the top edge, 0.5 the middle

export type CardOptions = {
  template: CardTemplate;
  format: CardFormat;
  photo: HTMLImageElement | null;
  /** The video's opener only: what the photo area shows at this moment (videoScenes.openerView). */
  photoView?: PhotoView;
  logo: HTMLImageElement | null;
  headline: string;
  subline: string;
  highlight: string;
  attribution: string;
  chip: ChipLabel;
  statValue: string;
  postHandle: string;
  postMeta: string;
  footer: string;
  handle: string;
  accent: string;
  dim: number;
  // Manual vertical nudge for the headline block: -1 (lower) … 0 (auto) … +1 (higher).
  // Lifts the whole text block by resizing the photo zone, so the heading moves even when
  // the text already fills its zone. Bounded so the layout stays valid at the extremes.
  headlineShift?: number;
  // false = leave out the corner badge and the GREATERNEWS strip. Videos carry ONE logo of their
  // own (a fixed mark in the top right corner, see videoScenes.ts), so the hero card drops its marks there.
  brandMarks?: boolean;
  // Key points: 2-3 short captions ("[THE FUND] Paid into the Ghana Sports Fund", label optional)
  // shown under the text only where the lower part of the card would otherwise be empty.
  points?: string[];
  // Look of the card (see CardStyle). Missing = classic.
  style?: CardStyle;
  // Videos only: how the story slides place their photo / footage (videoScenes.ts). Missing = framed.
  beatLayout?: BeatLayout;
  // Videos only: the live captions' design. Missing = panel.
  captionLook?: CaptionLook;
};

/**
 * The automatic runs rotate the looks so posts next to each other in the feed differ: position in
 * the run plus a number from the run label (a date like 2026-12-24-pm, or any other label).
 * The card style and the slide layout step at different rates, so the combinations vary too.
 */
export function rotationFor(label: string, index: number): { style: CardStyle; beatLayout: BeatLayout; captionLook: CaptionLook } {
  const m = /^(\d{4})-(\d{2})-(\d{2})(-pm)?/.exec(label);
  let base: number;
  if (m) {
    base = Math.floor(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])) / 86_400_000) * 2 + (m[4] ? 1 : 0);
  } else {
    base = [...label].reduce((sum, ch) => (sum * 31 + ch.charCodeAt(0)) % 9973, 0);
  }
  const n = CARD_STYLES.length;
  return {
    style: CARD_STYLES[(base + index) % n],
    beatLayout: BEAT_LAYOUTS[(base + 2 * index + 1) % n],
    captionLook: index % 3 === 2 && base % 4 === 3 ? 'phrase' : (base + index) % 2 ? 'pill' : 'panel',
  };
}

// How much of the card height the manual nudge can add to / remove from the photo zone.
const HEADLINE_SHIFT_RANGE = 0.14;

// Manual nudge raises (positive) or lowers (negative) the whole text block by resizing the
// photo zone above it. Clamped to a safe range so the photo and text zones stay usable.
function photoZoneFactor(base: number, shift?: number) {
  const clampedShift = Math.max(-1, Math.min(1, shift ?? 0));
  return Math.max(0.34, Math.min(0.7, base - clampedShift * HEADLINE_SHIFT_RANGE));
}

type CanvasCtx = CanvasRenderingContext2D & { letterSpacing?: string };

type HeadlineWord = {
  text: string;
  highlighted: boolean;
};

export const formatSizes: Record<CardFormat, { width: number; height: number; label: string; suffix: string }> = {
  portrait: { width: 1080, height: 1350, label: 'Portrait 4:5 — Facebook / Instagram feed', suffix: '4x5' },
  square: { width: 1080, height: 1080, label: 'Square 1:1 — X / WhatsApp', suffix: '1x1' },
  story: { width: 1080, height: 1920, label: 'Story 9:16 — Status / Reels cover', suffix: '9x16' },
};

// On a full-screen 9:16 frame (Reels, Status) the phone's notch / status bar and the app's own
// top bar cover roughly the top 14% (Meta's Reels safe-zone guidance), so a badge in the corner
// sat under the camera cut-out. Keep top-anchored brand marks below this line on tall frames.
export const STORY_SAFE_TOP = 0.145;

/** Where the logo stands on every card and video: the top right corner (in the middle of a video it stood on
 *  people's faces; owner, Dec 26). On a tall (9:16) frame that is below the notch, and a little further in,
 *  because phones taller than 9:16 cut about 6% off each side. deep_dive_build.py brand_header matches it. */
export function logoRect(width: number, height: number) {
  const tall = height / width > 1.5;
  const size = Math.round(width * (tall ? 0.1 : 0.085));
  return {
    x: Math.round(width * (tall ? 0.915 : 0.945)) - size,
    y: tall ? Math.round(height * STORY_SAFE_TOP) : Math.round(width * 0.055),
    w: size,
    h: size,
  };
}

export const templateMeta: Record<CardTemplate, { label: string; note: string }> = {
  headline: { label: 'Headline', note: 'The main story card — photo plus bold headline.' },
  quote: { label: 'Quote', note: 'A short attributed quote, spoken words front and center.' },
  update: { label: 'Update', note: 'Follow-up card with an UPDATE / DEVELOPING / BREAKING banner.' },
  stat: { label: 'Stat', note: 'One big number with what it means.' },
  recap: { label: 'Recap', note: 'Week in review — up to five headlines, one per line.' },
  post: { label: 'Social post', note: 'A statement rendered as a social-style post — our own graphic, no screenshot needed.' },
};

export const chipColors: Record<ChipLabel, string> = {
  UPDATE: '#4fd1a3',
  DEVELOPING: '#f3c457',
  BREAKING: '#e5484d',
};

const FONT_STACK = "'Poppins', 'IBM Plex Sans', sans-serif";
const BG = '#060606';

function normalizeWord(word: string) {
  return word.toLowerCase().replace(/[^\p{L}\p{N}']/gu, '');
}

function splitHeadlineWords(headline: string, highlight: string): HeadlineWord[] {
  const words = headline.split(/\s+/).filter(Boolean);
  const highlightWords = highlight.split(/\s+/).map(normalizeWord).filter(Boolean);

  if (highlightWords.length === 0) {
    return words.map((text) => ({ text, highlighted: false }));
  }

  const normalized = words.map(normalizeWord);
  let start = -1;

  for (let index = 0; index + highlightWords.length <= normalized.length; index += 1) {
    if (highlightWords.every((word, offset) => normalized[index + offset] === word)) {
      start = index;
      break;
    }
  }

  return words.map((text, index) => ({
    text,
    highlighted: start >= 0 && index >= start && index < start + highlightWords.length,
  }));
}

function layoutLines(ctx: CanvasRenderingContext2D, words: HeadlineWord[], maxWidth: number) {
  const spaceWidth = ctx.measureText(' ').width;
  const lines: HeadlineWord[][] = [];
  let line: HeadlineWord[] = [];
  let lineWidth = 0;

  for (const word of words) {
    const wordWidth = ctx.measureText(word.text).width;
    const extra = line.length > 0 ? spaceWidth : 0;

    if (line.length > 0 && lineWidth + extra + wordWidth > maxWidth) {
      lines.push(line);
      line = [word];
      lineWidth = wordWidth;
    } else {
      line.push(word);
      lineWidth += extra + wordWidth;
    }
  }

  if (line.length > 0) {
    lines.push(line);
  }

  return lines;
}

function drawWrappedBlock(
  ctx: CanvasRenderingContext2D,
  words: HeadlineWord[],
  options: {
    width: number;
    top: number;
    maxWidth: number;
    baseFontSize: number;
    minFontSize: number;
    maxLines: number;
    maxBottom: number;
    weight: number;
    accent: string;
    color: string;
    lineHeightFactor?: number;
  },
) {
  const lineHeightFactor = options.lineHeightFactor ?? 1.2;
  let fontSize = options.baseFontSize;
  let lines: HeadlineWord[][] = [];

  while (fontSize >= options.minFontSize) {
    ctx.font = `${options.weight} ${fontSize}px ${FONT_STACK}`;
    lines = layoutLines(ctx, words, options.maxWidth);
    const blockHeight = lines.length * fontSize * lineHeightFactor;
    if (lines.length <= options.maxLines && options.top + blockHeight <= options.maxBottom) {
      break;
    }
    fontSize -= 4;
  }

  ctx.font = `${options.weight} ${fontSize}px ${FONT_STACK}`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  const lineHeight = fontSize * lineHeightFactor;
  const spaceWidth = ctx.measureText(' ').width;

  lines.forEach((line, lineIndex) => {
    const lineWidth = line.reduce(
      (total, word, wordIndex) => total + ctx.measureText(word.text).width + (wordIndex > 0 ? spaceWidth : 0),
      0,
    );
    let x = (options.width - lineWidth) / 2;
    const y = options.top + lineIndex * lineHeight;

    for (const word of line) {
      ctx.fillStyle = word.highlighted ? options.accent : options.color;
      ctx.fillText(word.text, x, y);
      x += ctx.measureText(word.text).width + spaceWidth;
    }
  });

  return options.top + lines.length * lineHeight;
}

type BlockLayout = {
  lines: HeadlineWord[][];
  fontSize: number;
  lineHeight: number;
  height: number;
};

function fitBlock(
  ctx: CanvasRenderingContext2D,
  words: HeadlineWord[],
  options: { maxWidth: number; baseFontSize: number; minFontSize: number; maxLines: number; maxHeight: number; weight: number; lineHeightFactor?: number },
): BlockLayout {
  const factor = options.lineHeightFactor ?? 1.2;
  let fontSize = options.baseFontSize;
  let lines: HeadlineWord[][] = [];

  while (fontSize >= options.minFontSize) {
    ctx.font = `${options.weight} ${fontSize}px ${FONT_STACK}`;
    lines = layoutLines(ctx, words, options.maxWidth);
    if (lines.length <= options.maxLines && lines.length * fontSize * factor <= options.maxHeight) {
      break;
    }
    fontSize -= 4;
  }

  return { lines, fontSize, lineHeight: fontSize * factor, height: lines.length * fontSize * factor };
}

function paintBlock(
  ctx: CanvasRenderingContext2D,
  layout: BlockLayout,
  options: { width: number; top: number; weight: number; accent: string; color: string },
) {
  ctx.font = `${options.weight} ${layout.fontSize}px ${FONT_STACK}`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  const spaceWidth = ctx.measureText(' ').width;

  layout.lines.forEach((line, lineIndex) => {
    const lineWidth = line.reduce(
      (total, word, wordIndex) => total + ctx.measureText(word.text).width + (wordIndex > 0 ? spaceWidth : 0),
      0,
    );
    let x = (options.width - lineWidth) / 2;
    const y = options.top + lineIndex * layout.lineHeight;

    for (const word of line) {
      ctx.fillStyle = word.highlighted ? options.accent : options.color;
      ctx.fillText(word.text, x, y);
      x += ctx.measureText(word.text).width + spaceWidth;
    }
  });

  return options.top + layout.height;
}

// Keep only the lines that fit and mark the cut with an ellipsis. A fitted block can still
// overflow when even the smallest font needs more lines than the zone allows — this guarantees
// the returned height never exceeds maxLines * lineHeight.
function ellipsizeBlock(layout: BlockLayout, maxLines: number): BlockLayout {
  if (maxLines >= layout.lines.length) {
    return layout;
  }
  const lines = layout.lines.slice(0, Math.max(1, maxLines));
  const lastLine = lines[lines.length - 1];
  if (lastLine.length > 0) {
    const lastWord = lastLine[lastLine.length - 1];
    lines[lines.length - 1] = [
      ...lastLine.slice(0, -1),
      { ...lastWord, text: `${lastWord.text.replace(/[.,;:]+$/, '')}…` },
    ];
  }
  return { ...layout, lines, height: lines.length * layout.lineHeight };
}

// Trim a single line to fit a width, adding an ellipsis. Guards the footer/handle strips
// against a stray full-paragraph credit line (some Wikimedia Artist fields are essays).
function ellipsizeToWidth(ctx: CanvasRenderingContext2D, text: string, maxWidth: number) {
  if (ctx.measureText(text).width <= maxWidth) {
    return text;
  }
  let trimmed = text;
  while (trimmed.length > 1 && ctx.measureText(`${trimmed}…`).width > maxWidth) {
    trimmed = trimmed.slice(0, -1);
  }
  return `${trimmed.replace(/[\s·,;:-]+$/, '')}…`;
}

// Headline plus optional subline, vertically centered in the available zone.
// Short headlines get a capped size boost so the card never looks half-empty.
function fitHeadlineGroup(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  options: CardOptions,
  available: number,
  baseFontSize: number,
) {
  const words = splitHeadlineWords(options.headline || 'Type the headline in the Card Studio', options.highlight);
  const maxWidth = width * 0.88;
  const storyFormat = options.format === 'story';
  const hasSubline = options.subline.trim().length > 0;
  const gap = Math.round(height * 0.02);

  // Reserve room for the subline up front so a long headline can't swallow the whole zone
  // and shove the context text down into the footer.
  const sublineReserve = hasSubline ? Math.min(Math.round(available * 0.4), Math.round(height * 0.13)) : 0;
  const headlineBudget = Math.max(baseFontSize, available - (hasSubline ? sublineReserve + gap : 0));

  const boosted = fitBlock(ctx, words, {
    maxWidth,
    baseFontSize: Math.round(baseFontSize * 1.24),
    minFontSize: baseFontSize,
    maxLines: 2,
    maxHeight: headlineBudget,
    weight: 800,
  });

  const fitted =
    boosted.fontSize > baseFontSize && boosted.lines.length <= 2
      ? boosted
      : fitBlock(ctx, words, {
          maxWidth,
          baseFontSize,
          minFontSize: 34,
          maxLines: storyFormat ? 6 : 4,
          maxHeight: headlineBudget,
          weight: 800,
        });

  // Safety net: if even the smallest font overflows the budget, keep only the lines that fit.
  const headlineLineCap = Math.max(1, Math.floor(headlineBudget / fitted.lineHeight));
  const headline = ellipsizeBlock(fitted, Math.min(storyFormat ? 6 : 4, headlineLineCap));

  let subline: BlockLayout | null = null;
  if (hasSubline) {
    const sublineRoom = Math.max(0, available - headline.height - gap);
    const fittedSub = fitBlock(ctx, splitHeadlineWords(options.subline, ''), {
      maxWidth: width * 0.84,
      baseFontSize: Math.round(width * 0.031),
      minFontSize: Math.round(width * 0.022),
      maxLines: 4,
      maxHeight: sublineRoom,
      weight: 500,
      lineHeightFactor: 1.42,
    });
    const sublineLineCap = Math.max(1, Math.floor(sublineRoom / fittedSub.lineHeight));
    subline = ellipsizeBlock(fittedSub, Math.min(4, sublineLineCap));
  }

  const groupHeight = headline.height + (subline ? gap + subline.height : 0);
  return { headline, subline, gap, groupHeight };
}

// Upward-biased centering of the text group in its zone. The free space (slack) can only ever
// place the group between the brand strip and the footer, so overlap is impossible.
function placeGroupTop(zoneTop: number, available: number, groupHeight: number) {
  const slack = Math.max(0, available - groupHeight);
  // 0.5 would be dead-center; 0.3 lets short cards sit a touch higher by default.
  return zoneTop + slack * 0.3;
}

function paintHeadlineGroup(
  ctx: CanvasRenderingContext2D,
  width: number,
  top: number,
  group: { headline: BlockLayout; subline: BlockLayout | null; gap: number },
  accent: string,
) {
  const headlineBottom = paintBlock(ctx, group.headline, { width, top, weight: 800, accent, color: '#ffffff' });
  if (group.subline) {
    paintBlock(ctx, group.subline, { width, top: headlineBottom + group.gap, weight: 500, accent, color: 'rgba(255, 255, 255, 0.72)' });
  }
}

function tracePill(ctx: CanvasRenderingContext2D, x: number, y: number, width: number, height: number, radius: number) {
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + width - radius, y);
  ctx.arcTo(x + width, y, x + width, y + radius, radius);
  ctx.lineTo(x + width, y + height - radius);
  ctx.arcTo(x + width, y + height, x + width - radius, y + height, radius);
  ctx.lineTo(x + radius, y + height);
  ctx.arcTo(x, y + height, x, y + height - radius, radius);
  ctx.lineTo(x, y + radius);
  ctx.arcTo(x, y, x + radius, y, radius);
  ctx.closePath();
}

/** Where a photo that is too tall for its place is cut (0 keeps its top edge). Faces are near the top, and nearer the
 *  more upright the photo: at 0.3 for all, a third of the portraits lost the top of the head (Dec 2026). */
export function topAnchor(width: number, height: number): number {
  const upright = height / width;
  return upright >= 1.45 ? 0.1 : upright >= 1.2 ? 0.2 : 0.3;
}

/** `clear`: the part of the height above the text (a face is kept out of the rest). */
function drawPhotoCover(ctx: CanvasRenderingContext2D, photo: HTMLImageElement, width: number, height: number, view?: PhotoView, clear = 1) {
  const source = view ?? { source: photo, width: photo.width, height: photo.height, zoom: 1 };
  const scale = Math.max(width / source.width, height / source.height) * source.zoom;
  const drawnWidth = source.width * scale;
  const drawnHeight = source.height * scale;
  const cut = cutFor(source.source, { w: source.width, h: source.height }, { w: width, h: height }, source.zoom,
    { x: 0.5, y: view?.anchorY ?? topAnchor(source.width, source.height) }, clear);

  ctx.drawImage(source.source, (width - drawnWidth) * cut.x, (height - drawnHeight) * cut.y, drawnWidth, drawnHeight);
}

function drawPlaceholder(ctx: CanvasRenderingContext2D, width: number, height: number) {
  const glowOne = ctx.createRadialGradient(width * 0.3, height * 0.3, 0, width * 0.3, height * 0.3, width * 0.5);
  glowOne.addColorStop(0, 'rgba(243, 196, 87, 0.28)');
  glowOne.addColorStop(1, 'rgba(243, 196, 87, 0)');
  ctx.fillStyle = glowOne;
  ctx.fillRect(0, 0, width, height);

  const glowTwo = ctx.createRadialGradient(width * 0.75, height * 0.5, 0, width * 0.75, height * 0.5, width * 0.45);
  glowTwo.addColorStop(0, 'rgba(79, 209, 163, 0.22)');
  glowTwo.addColorStop(1, 'rgba(79, 209, 163, 0)');
  ctx.fillStyle = glowTwo;
  ctx.fillRect(0, 0, width, height);
}

// The card photo, blurred and darkened across the whole card (the immersive style's backdrop).
// Drawn small then scaled up, which blurs cheaply and the same way in every browser.
function drawSoftBackdrop(ctx: CanvasCtx, photo: HTMLImageElement, width: number, height: number) {
  const small = document.createElement('canvas');
  small.width = Math.max(8, Math.round(width / 14));
  small.height = Math.max(8, Math.round(height / 14));
  const sctx = small.getContext('2d');
  if (!sctx) return;
  if ('filter' in sctx) sctx.filter = 'blur(2px)';
  drawPhotoCover(sctx, photo, small.width, small.height);
  ctx.save();
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(small, -width * 0.04, -height * 0.04, width * 1.08, height * 1.08);
  ctx.restore();
  ctx.fillStyle = 'rgba(6, 6, 6, 0.48)';
  ctx.fillRect(0, 0, width, height);
  // Darker toward the bottom, where the text sits.
  const shade = ctx.createLinearGradient(0, height * 0.45, 0, height);
  shade.addColorStop(0, 'rgba(6, 6, 6, 0)');
  shade.addColorStop(1, 'rgba(6, 6, 6, 0.5)');
  ctx.fillStyle = shade;
  ctx.fillRect(0, height * 0.45, width, height * 0.55);
}

function drawBase(ctx: CanvasCtx, width: number, height: number, photoHeight: number, options: CardOptions) {
  ctx.fillStyle = BG;
  ctx.fillRect(0, 0, width, height);
  const style = options.style ?? 'classic';
  const immersive = style === 'immersive' && options.photo !== null;
  if (immersive && options.photo) {
    drawSoftBackdrop(ctx, options.photo, width, height);
  }

  // The sharp photo. Immersive: drawn on its own layer whose lower part fades out, so the photo
  // melts into its blurred copy instead of into black.
  const layer = immersive ? document.createElement('canvas') : null;
  if (layer) {
    layer.width = width;
    layer.height = photoHeight;
  }
  const pctx = (layer ? layer.getContext('2d') : ctx) as CanvasCtx | null;
  if (!pctx) return;
  pctx.save();
  pctx.beginPath();
  pctx.rect(0, 0, width, photoHeight);
  pctx.clip();
  if (options.photo) {
    // Where the photo starts to fade out; on a video's opening card the live caption stands a little higher.
    const clear = Math.min(style === 'band' ? 1 : immersive ? 0.75 : 0.82, options.photoView ? 0.7 : 1);
    drawPhotoCover(pctx, options.photo, width, photoHeight, options.photoView, clear);
  } else {
    drawPlaceholder(pctx, width, photoHeight);
  }
  if (options.dim > 0) {
    pctx.fillStyle = `rgba(0, 0, 0, ${options.dim})`;
    pctx.fillRect(0, 0, width, photoHeight);
  }
  pctx.restore();

  if (layer) {
    pctx.globalCompositeOperation = 'destination-in';
    const mask = pctx.createLinearGradient(0, photoHeight * 0.55, 0, photoHeight);
    mask.addColorStop(0, 'rgba(0, 0, 0, 1)');
    mask.addColorStop(1, 'rgba(0, 0, 0, 0)');
    pctx.fillStyle = mask;
    pctx.fillRect(0, 0, width, photoHeight);
    pctx.globalCompositeOperation = 'source-over';
    ctx.drawImage(layer, 0, 0);
    return;
  }
  if (style === 'band') {
    return; // a hard edge: the accent band (drawBrandStrip) sits right on the photo
  }

  // Only the lowest part of the photo melts into the panel (it began halfway down, darkening half the photo).
  const fade = ctx.createLinearGradient(0, photoHeight * 0.64, 0, photoHeight);
  fade.addColorStop(0, 'rgba(6, 6, 6, 0)');
  fade.addColorStop(1, 'rgba(6, 6, 6, 1)');
  ctx.fillStyle = fade;
  ctx.fillRect(0, photoHeight * 0.64, width, photoHeight * 0.36 + 2);
}

function drawLogoBadge(ctx: CanvasCtx, width: number, options: CardOptions) {
  if (options.brandMarks === false) {
    return;
  }
  const { x: badgeX, y: badgeTop, w: badgeSize } = logoRect(width, formatSizes[options.format].height);

  tracePill(ctx, badgeX, badgeTop, badgeSize, badgeSize, Math.round(badgeSize * 0.22));
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
  ctx.lineWidth = Math.max(3, Math.round(width * 0.004));
  ctx.stroke();
  ctx.fillStyle = 'rgba(0, 0, 0, 0.35)';
  ctx.fill();

  if (options.logo) {
    const pad = Math.round(badgeSize * 0.16);
    const inner = badgeSize - pad * 2;
    const scale = Math.min(inner / options.logo.width, inner / options.logo.height);
    const drawnWidth = options.logo.width * scale;
    const drawnHeight = options.logo.height * scale;
    ctx.drawImage(
      options.logo,
      badgeX + (badgeSize - drawnWidth) / 2,
      badgeTop + (badgeSize - drawnHeight) / 2,
      drawnWidth,
      drawnHeight,
    );
  } else {
    ctx.fillStyle = '#ffffff';
    ctx.font = `800 ${Math.round(badgeSize * 0.42)}px ${FONT_STACK}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('GN', badgeX + badgeSize / 2, badgeTop + badgeSize / 2 + badgeSize * 0.03);
  }
}

function drawBrandStrip(ctx: CanvasCtx, width: number, y: number, options: CardOptions) {
  const brandFontSize = Math.round(width * 0.028);
  if (options.style === 'band') {
    // A solid accent band across the card, starting right at the photo's edge. Cards carry the
    // wordmark in it; in a video (one logo of its own) it is a thinner plain bar.
    const bandTop = y - Math.round(width * 0.012);
    const bandH = options.brandMarks === false ? Math.round(brandFontSize * 0.55) : Math.round(brandFontSize * 2.3);
    ctx.fillStyle = options.accent;
    ctx.fillRect(0, bandTop, width, bandH);
    if (options.brandMarks !== false) {
      ctx.font = `800 ${brandFontSize}px ${FONT_STACK}`;
      ctx.letterSpacing = `${Math.round(brandFontSize * 0.28)}px`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = BG;
      ctx.fillText('GREATERNEWS', width / 2, bandTop + bandH / 2 + brandFontSize * 0.05);
      ctx.letterSpacing = '0px';
    }
    return bandTop + bandH;
  }
  if (options.brandMarks === false) {
    // Same spacing, no wordmark: a short accent rule keeps the photo / headline seam.
    ctx.strokeStyle = options.accent;
    ctx.lineWidth = Math.max(4, Math.round(width * 0.005));
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(width / 2 - Math.round(width * 0.04), y + brandFontSize * 0.55);
    ctx.lineTo(width / 2 + Math.round(width * 0.04), y + brandFontSize * 0.55);
    ctx.stroke();
    ctx.lineCap = 'butt';
    return y + brandFontSize;
  }
  ctx.font = `700 ${brandFontSize}px ${FONT_STACK}`;
  ctx.letterSpacing = `${Math.round(brandFontSize * 0.28)}px`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  ctx.fillStyle = 'rgba(255, 255, 255, 0.66)';
  const brandText = 'GREATERNEWS';
  ctx.fillText(brandText, width / 2, y);
  const brandWidth = ctx.measureText(brandText).width;
  ctx.letterSpacing = '0px';

  const ruleLength = Math.round(width * 0.055);
  const ruleY = y + brandFontSize * 0.55;
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.35)';
  ctx.lineWidth = 3;
  ctx.beginPath();
  ctx.moveTo(width / 2 - brandWidth / 2 - 28 - ruleLength, ruleY);
  ctx.lineTo(width / 2 - brandWidth / 2 - 28, ruleY);
  ctx.moveTo(width / 2 + brandWidth / 2 + 28, ruleY);
  ctx.lineTo(width / 2 + brandWidth / 2 + 28 + ruleLength, ruleY);
  ctx.stroke();

  return y + brandFontSize;
}

function drawBottomStrips(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const handleText = options.handle.trim();
  const footerText = options.footer.trim();
  const maxLineWidth = width * 0.9;

  if (handleText) {
    ctx.font = `600 ${Math.round(width * 0.021)}px ${FONT_STACK}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    ctx.fillStyle = 'rgba(255, 255, 255, 0.75)';
    ctx.fillText(ellipsizeToWidth(ctx, handleText, maxLineWidth), width / 2, height - Math.round(height * (footerText ? 0.052 : 0.028)));
  }

  if (footerText) {
    ctx.font = `500 ${Math.round(width * 0.017)}px ${FONT_STACK}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
    ctx.fillText(ellipsizeToWidth(ctx, footerText, maxLineWidth), width / 2, height - Math.round(height * 0.024));
  }
}

function bottomReserve(height: number, options: CardOptions) {
  const hasFooter = options.footer.trim().length > 0;
  const hasHandle = options.handle.trim().length > 0;
  return Math.round(height * (0.03 + (hasFooter ? 0.03 : 0) + (hasHandle ? 0.035 : 0)));
}

function drawChip(ctx: CanvasCtx, width: number, y: number, label: ChipLabel) {
  const fontSize = Math.round(width * 0.024);
  ctx.font = `800 ${fontSize}px ${FONT_STACK}`;
  ctx.letterSpacing = `${Math.round(fontSize * 0.14)}px`;
  const textWidth = ctx.measureText(label).width;
  ctx.letterSpacing = '0px';
  const padX = Math.round(width * 0.024);
  const chipWidth = textWidth + padX * 2;
  const chipHeight = Math.round(fontSize * 2.1);
  const x = (width - chipWidth) / 2;

  tracePill(ctx, x, y, chipWidth, chipHeight, chipHeight / 2);
  ctx.fillStyle = chipColors[label];
  ctx.fill();
  ctx.font = `800 ${fontSize}px ${FONT_STACK}`;
  ctx.letterSpacing = `${Math.round(fontSize * 0.14)}px`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = '#081110';
  ctx.fillText(label, width / 2, y + chipHeight / 2 + 1);
  ctx.letterSpacing = '0px';

  return y + chipHeight;
}

// ---- key points: the captions that fill an otherwise empty lower card ----------------------------

export type KeyPoint = { label: string; text: string };

const POINT_LABEL = /^\s*\[([^\]]{1,28})\]\s*/;

// "[THE FUND] Paid into the Ghana Sports Fund" -> { label: 'THE FUND', text: 'Paid into…' }. At most 3.
export function parseKeyPoints(points: string[] | undefined): KeyPoint[] {
  return (points ?? [])
    .map((raw) => {
      const line = String(raw ?? '');
      const match = POINT_LABEL.exec(line);
      return { label: match ? match[1].trim().toUpperCase() : '', text: (match ? line.slice(match[0].length) : line).trim() };
    })
    .filter((point) => point.text.length > 0)
    .slice(0, 3);
}

// Key points from a card's video captions when it has none of its own: up to 3, skipping captions
// that only repeat the headline or the stat number (the card already shows those).
export function pointsFromScenes(scenes: string[] | undefined, headline: string, statValue = ''): string[] {
  const keyWords = (text: string) => new Set((text.toLowerCase().match(/[\p{L}\p{N}¢$%.']+/gu) ?? []).filter((word) => word.length > 3));
  const head = keyWords(headline);
  const statNumbers = statValue.match(/\d+(?:[.,]\d+)?/g) ?? [];
  return (scenes ?? [])
    .map((scene) => String(scene ?? '').trim())
    .filter((scene) => {
      const text = scene.replace(POINT_LABEL, '');
      if (!text) return false;
      if (statNumbers.some((number) => text.includes(number))) return false;
      const words = keyWords(text);
      const shared = [...words].filter((word) => head.has(word)).length;
      return words.size === 0 || shared / words.size < 0.6;
    })
    .slice(0, 3);
}

type PointsLayout = {
  rows: Array<{ label: string; block: BlockLayout }>;
  labelFont: number;
  labelWidth: number;
  gutter: number;
  pad: number;
  gap: number;
  panelWidth: number;
  height: number;
};

function lineWidthOf(ctx: CanvasRenderingContext2D, line: HeadlineWord[]) {
  const space = ctx.measureText(' ').width;
  return line.reduce((total, word, index) => total + ctx.measureText(word.text).width + (index > 0 ? space : 0), 0);
}

function measureLabel(ctx: CanvasRenderingContext2D, label: string, fontSize: number) {
  ctx.font = `800 ${fontSize}px ${FONT_STACK}`;
  ctx.letterSpacing = `${Math.round(fontSize * 0.12)}px`;
  const measured = ctx.measureText(label).width;
  ctx.letterSpacing = '0px';
  return measured;
}

// Lays out as many points as fit in `room` (never a partial point). null = none fit.
function fitKeyPoints(ctx: CanvasRenderingContext2D, width: number, points: string[] | undefined, room: number): PointsLayout | null {
  const items = parseKeyPoints(points);
  if (items.length === 0 || room <= 0) {
    return null;
  }
  const textFont = Math.round(width * 0.032);
  const labelFont = Math.round(width * 0.018);
  const pad = Math.round(width * 0.026);
  const gap = Math.round(textFont * 0.6);
  const gutter = Math.round(width * 0.026);
  const hasLabels = items.some((item) => item.label);
  const labelWidth = hasLabels
    ? Math.min(width * 0.28, Math.max(...items.map((item) => measureLabel(ctx, item.label || '•', labelFont))))
    : Math.round(textFont * 0.4);
  const textMax = width * 0.86 - pad * 2 - labelWidth - gutter;

  const rows: PointsLayout['rows'] = [];
  let used = pad * 2;
  for (const item of items) {
    const block = ellipsizeBlock(
      fitBlock(ctx, splitHeadlineWords(item.text, ''), {
        maxWidth: textMax,
        baseFontSize: textFont,
        minFontSize: Math.round(width * 0.026),
        maxLines: 2,
        maxHeight: textFont * 1.3 * 2,
        weight: 600,
        lineHeightFactor: 1.3,
      }),
      2,
    );
    const need = block.height + (rows.length > 0 ? gap : 0);
    if (used + need > room) {
      break;
    }
    rows.push({ label: item.label, block });
    used += need;
  }
  if (rows.length === 0) {
    return null;
  }
  let textWidth = 0;
  for (const row of rows) {
    ctx.font = `600 ${row.block.fontSize}px ${FONT_STACK}`;
    for (const line of row.block.lines) {
      textWidth = Math.max(textWidth, lineWidthOf(ctx, line));
    }
  }
  return { rows, labelFont, labelWidth, gutter, pad, gap, panelWidth: pad * 2 + labelWidth + gutter + textWidth, height: used };
}

// A soft panel with one row per point: gold label (or dot) on the left, the caption on the right.
function paintKeyPoints(ctx: CanvasRenderingContext2D, width: number, top: number, layout: PointsLayout, accent: string) {
  const x0 = Math.round((width - layout.panelWidth) / 2);
  tracePill(ctx, x0, top, layout.panelWidth, layout.height, Math.round(layout.pad * 0.7));
  ctx.fillStyle = 'rgba(255, 255, 255, 0.06)';
  ctx.fill();
  ctx.fillStyle = accent;
  ctx.fillRect(x0, top + layout.pad, Math.max(3, Math.round(width * 0.004)), layout.height - layout.pad * 2);

  let y = top + layout.pad;
  for (const row of layout.rows) {
    const firstLineMiddle = y + row.block.fontSize * 0.62;
    const labelRight = x0 + layout.pad + layout.labelWidth;
    if (row.label) {
      ctx.font = `800 ${layout.labelFont}px ${FONT_STACK}`;
      ctx.letterSpacing = `${Math.round(layout.labelFont * 0.12)}px`;
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = accent;
      ctx.fillText(row.label, labelRight, firstLineMiddle, layout.labelWidth);
      ctx.letterSpacing = '0px';
    } else {
      ctx.beginPath();
      ctx.arc(labelRight - row.block.fontSize * 0.14, firstLineMiddle, row.block.fontSize * 0.14, 0, Math.PI * 2);
      ctx.fillStyle = accent;
      ctx.fill();
    }
    ctx.font = `600 ${row.block.fontSize}px ${FONT_STACK}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillStyle = 'rgba(255, 255, 255, 0.92)';
    row.block.lines.forEach((line, index) => {
      ctx.fillText(line.map((word) => word.text).join(' '), labelRight + layout.gutter, y + index * row.block.lineHeight);
    });
    y += row.block.height + layout.gap;
  }
}

// Points go in only when the space under the text group is big enough to look empty.
function pointsForRoom(ctx: CanvasRenderingContext2D, width: number, height: number, options: CardOptions, room: number) {
  return room > height * 0.08 ? fitKeyPoints(ctx, width, options.points, room) : null;
}

function drawHeadlineTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  // Photo zone trimmed so the brand strip and text sit higher, leaving room for a readable subline.
  // The manual nudge shrinks (heading up) or grows (heading down) this zone.
  // A 9:16 frame (video opening, Deep Dive cover, Status) with key points gives the photo a little
  // less height so the points fit instead of leaving the lower third empty.
  const storyPoints = options.format === 'story' && parseKeyPoints(options.points).length > 0;
  const baseFactor = options.format === 'square' ? 0.5 : options.format === 'story' ? (storyPoints ? 0.5 : 0.6) : 0.55;
  const photoHeight = Math.round(height * photoZoneFactor(baseFactor, options.headlineShift));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  const groupTop = brandBottom + Math.round(height * 0.024);
  const available = height - bottomReserve(height, options) - groupTop;
  const group = fitHeadlineGroup(ctx, width, height, options, available, Math.round(width * (options.format === 'square' ? 0.056 : 0.062)));

  const pointsGap = Math.round(height * 0.032);
  const points = pointsForRoom(ctx, width, height, options, available - group.groupHeight - pointsGap);
  const top = placeGroupTop(groupTop, available, group.groupHeight + (points ? pointsGap + points.height : 0));
  paintHeadlineGroup(ctx, width, top, group, options.accent);
  if (points) {
    paintKeyPoints(ctx, width, top + group.groupHeight + pointsGap, points, options.accent);
  }

  drawBottomStrips(ctx, width, height, options);
}

function drawUpdateTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const storyPoints = options.format === 'story' && parseKeyPoints(options.points).length > 0;
  const photoHeight = Math.round(height * photoZoneFactor(options.format === 'square' ? 0.48 : storyPoints ? 0.48 : 0.56, options.headlineShift));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  const groupTop = brandBottom + Math.round(height * 0.018);
  const chipFontSize = Math.round(width * 0.024);
  const chipHeight = Math.round(chipFontSize * 2.1);
  const chipGap = Math.round(height * 0.02);
  const available = height - bottomReserve(height, options) - groupTop - chipHeight - chipGap;
  const group = fitHeadlineGroup(ctx, width, height, options, available, Math.round(width * 0.054));

  const pointsGap = Math.round(height * 0.032);
  const points = pointsForRoom(ctx, width, height, options, available - group.groupHeight - pointsGap);
  const chipTop = placeGroupTop(groupTop, available, group.groupHeight + (points ? pointsGap + points.height : 0));
  const chipBottom = drawChip(ctx, width, chipTop, options.chip);
  paintHeadlineGroup(ctx, width, chipBottom + chipGap, group, options.accent);
  if (points) {
    paintKeyPoints(ctx, width, chipBottom + chipGap + group.groupHeight + pointsGap, points, options.accent);
  }

  drawBottomStrips(ctx, width, height, options);
}

function drawQuoteTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const photoHeight = Math.round(height * (options.format === 'square' ? 0.42 : 0.5));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  const glyphSize = Math.round(width * 0.13);
  ctx.font = `800 ${glyphSize}px Georgia, serif`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'alphabetic';
  ctx.fillStyle = options.accent;
  const glyphTop = brandBottom + Math.round(height * 0.012);
  ctx.fillText('“', width / 2, glyphTop + glyphSize * 0.78);

  const words = splitHeadlineWords(options.headline || 'Paste the exact quote here', '');
  const quoteBottom = drawWrappedBlock(ctx, words, {
    width,
    top: glyphTop + Math.round(glyphSize * 0.75),
    maxWidth: width * 0.84,
    baseFontSize: Math.round(width * 0.048),
    minFontSize: 30,
    maxLines: options.format === 'story' ? 8 : 6,
    maxBottom: height - bottomReserve(height, options) - Math.round(height * 0.05),
    weight: 600,
    accent: options.accent,
    color: '#ffffff',
    lineHeightFactor: 1.32,
  });

  const attribution = options.attribution.trim();
  if (attribution) {
    ctx.font = `700 ${Math.round(width * 0.026)}px ${FONT_STACK}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = options.accent;
    ctx.fillText(`— ${attribution}`, width / 2, quoteBottom + Math.round(height * 0.02));
  }

  drawBottomStrips(ctx, width, height, options);
}

function drawStatTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const photoHeight = Math.round(height * (options.format === 'square' ? 0.36 : 0.44));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  const statValue = options.statValue.trim() || '0';
  let statFontSize = Math.round(width * 0.17);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  while (statFontSize > 60) {
    ctx.font = `800 ${statFontSize}px ${FONT_STACK}`;
    if (ctx.measureText(statValue).width <= width * 0.86) {
      break;
    }
    statFontSize -= 8;
  }
  const statTop = brandBottom + Math.round(height * 0.02);
  ctx.fillStyle = options.accent;
  ctx.fillText(statValue, width / 2, statTop);

  const words = splitHeadlineWords(options.headline || 'What this number means', options.highlight);
  const maxBottom = height - bottomReserve(height, options);
  let cursor = drawWrappedBlock(ctx, words, {
    width,
    top: statTop + Math.round(statFontSize * 1.16),
    maxWidth: width * 0.84,
    baseFontSize: Math.round(width * 0.04),
    minFontSize: 26,
    maxLines: options.format === 'story' ? 6 : 4,
    maxBottom,
    weight: 600,
    accent: options.accent,
    color: '#ffffff',
    lineHeightFactor: 1.3,
  });

  // The number's context sentence, then the key points: a stat card used to stop at the label and
  // leave the lower half of the card empty.
  const subline = options.subline.trim();
  if (subline) {
    const gap = Math.round(height * 0.018);
    const block = ellipsizeBlock(
      fitBlock(ctx, splitHeadlineWords(subline, ''), {
        maxWidth: width * 0.84,
        baseFontSize: Math.round(width * 0.03),
        minFontSize: Math.round(width * 0.024),
        maxLines: 3,
        maxHeight: Math.max(0, maxBottom - cursor - gap),
        weight: 500,
        lineHeightFactor: 1.4,
      }),
      3,
    );
    if (block.lines.length > 0 && cursor + gap + block.height <= maxBottom) {
      cursor = paintBlock(ctx, block, { width, top: cursor + gap, weight: 500, accent: options.accent, color: 'rgba(255, 255, 255, 0.72)' });
    }
  }
  const pointsGap = Math.round(height * 0.03);
  const points = pointsForRoom(ctx, width, height, options, maxBottom - cursor - pointsGap - Math.round(height * 0.012));
  if (points) {
    paintKeyPoints(ctx, width, cursor + pointsGap, points, options.accent);
  }

  drawBottomStrips(ctx, width, height, options);
}

function drawRecapTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const photoHeight = Math.round(height * (options.format === 'square' ? 0.26 : 0.3));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  ctx.font = `800 ${Math.round(width * 0.05)}px ${FONT_STACK}`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  ctx.fillStyle = options.accent;
  const titleTop = brandBottom + Math.round(height * 0.016);
  ctx.fillText('THE WEEK IN REVIEW', width / 2, titleTop);
  let cursor = titleTop + Math.round(width * 0.05 * 1.2);

  const subtitle = options.attribution.trim();
  if (subtitle) {
    ctx.font = `600 ${Math.round(width * 0.022)}px ${FONT_STACK}`;
    ctx.fillStyle = 'rgba(255, 255, 255, 0.6)';
    ctx.fillText(subtitle, width / 2, cursor);
    cursor += Math.round(width * 0.022 * 1.6);
  }

  const items = options.headline
    .split(/\n+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .slice(0, 5);

  const maxBottom = height - bottomReserve(height, options);
  const listTop = cursor + Math.round(height * 0.014);
  const leftMargin = Math.round(width * 0.1);
  const textLeft = leftMargin + Math.round(width * 0.055);
  const maxTextWidth = width - textLeft - Math.round(width * 0.08);

  let itemFontSize = Math.round(width * 0.03);
  let layout: Array<{ number: string; lines: HeadlineWord[][] }> = [];
  let totalHeight = 0;

  while (itemFontSize >= 20) {
    ctx.font = `600 ${itemFontSize}px ${FONT_STACK}`;
    layout = items.map((item, index) => ({
      number: String(index + 1),
      lines: layoutLines(ctx, splitHeadlineWords(item, ''), maxTextWidth),
    }));
    const gap = itemFontSize * 1.1;
    totalHeight = layout.reduce((sum, entry) => sum + entry.lines.length * itemFontSize * 1.3 + gap, 0);
    if (listTop + totalHeight <= maxBottom) {
      break;
    }
    itemFontSize -= 2;
  }

  let y = listTop;
  const lineHeight = itemFontSize * 1.3;
  const gap = itemFontSize * 1.1;

  layout.forEach((entry, entryIndex) => {
    ctx.font = `800 ${itemFontSize}px ${FONT_STACK}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillStyle = options.accent;
    ctx.fillText(entry.number, leftMargin, y);

    ctx.font = `600 ${itemFontSize}px ${FONT_STACK}`;
    const spaceWidth = ctx.measureText(' ').width;
    entry.lines.forEach((line, lineIndex) => {
      let x = textLeft;
      ctx.fillStyle = '#ffffff';
      for (const word of line) {
        ctx.fillText(word.text, x, y + lineIndex * lineHeight);
        x += ctx.measureText(word.text).width + spaceWidth;
      }
    });

    y += entry.lines.length * lineHeight + gap;

    if (entryIndex < layout.length - 1) {
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.12)';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(leftMargin, y - gap / 2);
      ctx.lineTo(width - Math.round(width * 0.08), y - gap / 2);
      ctx.stroke();
    }
  });

  drawBottomStrips(ctx, width, height, options);
}

function drawPostTemplate(ctx: CanvasCtx, width: number, height: number, options: CardOptions) {
  const photoHeight = Math.round(height * (options.format === 'square' ? 0.24 : 0.28));
  drawBase(ctx, width, height, photoHeight, options);
  drawLogoBadge(ctx, width, options);
  const brandBottom = drawBrandStrip(ctx, width, photoHeight + Math.round(height * 0.006), options);

  const name = options.attribution.trim() || 'Name of the speaker';
  const postHandle = options.postHandle.trim();
  const postMeta = options.postMeta.trim();
  const text = options.headline.trim() || 'Paste their exact words here';

  const boxX = Math.round(width * 0.08);
  const boxWidth = width - boxX * 2;
  const pad = Math.round(width * 0.05);
  const avatarSize = Math.round(width * 0.085);
  const boxTop = brandBottom + Math.round(height * 0.028);
  const maxBoxBottom = height - bottomReserve(height, options) - Math.round(height * 0.02);
  const textMaxWidth = boxWidth - pad * 2;

  // Fit the post text first so the box height can wrap around it.
  const words = splitHeadlineWords(text, '');
  let fontSize = Math.round(width * 0.042);
  let lines: HeadlineWord[][] = [];
  const nameFontSize = Math.round(width * 0.03);
  const handleFontSize = Math.round(width * 0.023);
  const metaFontSize = Math.round(width * 0.021);
  const headerHeight = Math.max(avatarSize, nameFontSize + handleFontSize + 10);

  while (fontSize >= 26) {
    ctx.font = `600 ${fontSize}px ${FONT_STACK}`;
    lines = layoutLines(ctx, words, textMaxWidth);
    const textHeight = lines.length * fontSize * 1.34;
    const boxHeight = pad + headerHeight + Math.round(height * 0.022) + textHeight + (postMeta ? metaFontSize * 2.6 : pad * 0.6) + pad * 0.8;
    if (boxTop + boxHeight <= maxBoxBottom) {
      break;
    }
    fontSize -= 3;
  }

  ctx.font = `600 ${fontSize}px ${FONT_STACK}`;
  const lineHeight = fontSize * 1.34;
  const textHeight = lines.length * lineHeight;
  const boxHeight = pad + headerHeight + Math.round(height * 0.022) + textHeight + (postMeta ? metaFontSize * 2.6 : pad * 0.6) + pad * 0.8;

  tracePill(ctx, boxX, boxTop, boxWidth, boxHeight, Math.round(width * 0.03));
  ctx.fillStyle = 'rgba(255, 255, 255, 0.055)';
  ctx.fill();
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.14)';
  ctx.lineWidth = 2;
  ctx.stroke();

  // Avatar circle with initials.
  const avatarX = boxX + pad + avatarSize / 2;
  const avatarY = boxTop + pad + avatarSize / 2;
  ctx.beginPath();
  ctx.arc(avatarX, avatarY, avatarSize / 2, 0, Math.PI * 2);
  ctx.fillStyle = options.accent;
  ctx.fill();
  const initials = name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((word) => word[0]?.toUpperCase() ?? '')
    .join('');
  ctx.fillStyle = '#081110';
  ctx.font = `800 ${Math.round(avatarSize * 0.42)}px ${FONT_STACK}`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(initials || 'GN', avatarX, avatarY + 1);

  // Name and handle.
  const headerTextX = boxX + pad + avatarSize + Math.round(width * 0.024);
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  ctx.font = `700 ${nameFontSize}px ${FONT_STACK}`;
  ctx.fillStyle = '#ffffff';
  ctx.fillText(name, headerTextX, boxTop + pad + (avatarSize - headerHeight) / 2 + 2, boxWidth - (headerTextX - boxX) - pad);
  if (postHandle) {
    ctx.font = `500 ${handleFontSize}px ${FONT_STACK}`;
    ctx.fillStyle = 'rgba(255, 255, 255, 0.55)';
    ctx.fillText(postHandle, headerTextX, boxTop + pad + (avatarSize - headerHeight) / 2 + nameFontSize + 8);
  }

  // Post text, left aligned.
  const textTop = boxTop + pad + headerHeight + Math.round(height * 0.022);
  ctx.font = `600 ${fontSize}px ${FONT_STACK}`;
  const spaceWidth = ctx.measureText(' ').width;
  lines.forEach((line, lineIndex) => {
    let x = boxX + pad;
    const y = textTop + lineIndex * lineHeight;
    ctx.fillStyle = '#ffffff';
    for (const word of line) {
      ctx.fillText(word.text, x, y);
      x += ctx.measureText(word.text).width + spaceWidth;
    }
  });

  // Divider + meta line.
  if (postMeta) {
    const metaY = textTop + textHeight + metaFontSize * 0.9;
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.12)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(boxX + pad, metaY);
    ctx.lineTo(boxX + boxWidth - pad, metaY);
    ctx.stroke();
    ctx.font = `500 ${metaFontSize}px ${FONT_STACK}`;
    ctx.fillStyle = 'rgba(255, 255, 255, 0.5)';
    ctx.fillText(postMeta, boxX + pad, metaY + metaFontSize * 0.7);
  }

  drawBottomStrips(ctx, width, height, options);
}

export function drawCard(canvas: HTMLCanvasElement, options: CardOptions) {
  const { width, height } = formatSizes[options.format];
  canvas.width = width;
  canvas.height = height;

  const ctx = canvas.getContext('2d') as CanvasCtx | null;
  if (!ctx) {
    return;
  }

  switch (options.template) {
    case 'quote':
      drawQuoteTemplate(ctx, width, height, options);
      break;
    case 'update':
      drawUpdateTemplate(ctx, width, height, options);
      break;
    case 'stat':
      drawStatTemplate(ctx, width, height, options);
      break;
    case 'recap':
      drawRecapTemplate(ctx, width, height, options);
      break;
    case 'post':
      drawPostTemplate(ctx, width, height, options);
      break;
    default:
      drawHeadlineTemplate(ctx, width, height, options);
  }
}
