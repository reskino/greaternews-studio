import type { CardOptions } from './cardEngine';
import { drawCard, formatSizes } from './cardEngine';
import { PROXY, proxyFetch } from './proxy';
import { speakable } from './speakable';
import { leadingSilence, pauseStarts, tokenMap } from './voiceTiming';
import { buildScenes, captionAlpha, drawBlurredCover, drawBrandBug, drawMediaFrame, drawOverlay, drawSubtitle, estimatedStarts, openerCut, openerView, shareOpenerClip, wordsAlpha } from './videoScenes';
import type { BeatClip, BeatMedia, VideoScene } from './videoScenes';
import { scheduleBed } from './videoAudio';
import type { VideoSound } from './videoAudio';
import { Muxer, ArrayBufferTarget } from 'mp4-muxer';

export type { VideoSound } from './videoAudio';

export type VideoExportResult = {
  blob: Blob;
  extension: 'mp4' | 'webm';
};

export type VideoMotion = 'subtle' | 'dynamic' | 'minimal';
export type VideoVoice = 'none' | 'google' | 'elevenlabs' | 'groq' | 'kokoro'; // kokoro: the PC's own offline voice (helper only)

export type VideoConfig = {
  scenes?: string[];
  narration?: string[];
  beatPhotos?: BeatMedia[]; // a photo or a real news clip per beat (see newsClips.ts)
  openerClip?: BeatClip | null; // footage of the story the opening card cuts to (its own video element)
  motion?: VideoMotion;
  sound?: VideoSound;
  musicUrl?: string; // a user-provided music track (overrides the synth bed when set)
  voice?: VideoVoice;
  voiceName?: string; // specific voice within the engine (e.g. a Groq/Orpheus voice)
  hook?: string; // spoken opener over the headline card (blank: the voice reads the headline)
  question?: string; // spoken close that invites comments (blank: "What do you think? Tell us in the comments.")
  requireVoice?: boolean; // automatic renders: throw rather than make a silent video when the voice fails
  // No voice (the music edition): each slide stays up long enough to READ its line, and the line runs
  // as the live caption, so the captions tell the whole story over the music.
  readAlong?: boolean;
};

// Reading pace for read-along captions: ~2.6 words a second, comfortable in 3-word groups.
const READ_MS_PER_WORD = 380;

type MotionSpec = { zoom: number; transition: 'crossfade' | 'slide' | 'cut'; transitionMs: number };

const MOTION: Record<VideoMotion, MotionSpec> = {
  subtle: { zoom: 0.035, transition: 'crossfade', transitionMs: 450 },
  dynamic: { zoom: 0.07, transition: 'slide', transitionMs: 380 },
  minimal: { zoom: 0, transition: 'cut', transitionMs: 0 },
};

const HOLD_MS = 300;
const TAIL_MS = 250; // after the voice; it was longer, a still card nobody waits for
const FPS = 30;
const AUDIO_SR = 48000; // encode audio at 48k so AAC/opus is universally compatible
const VIDEO_BITRATE = 8_000_000;
const AUDIO_BITRATE = 192_000;
// Voiceover endpoint: the hosted Cloudflare proxy when set (works on any device), otherwise the
// local resolver (scripts/resolver.py) for desktop use. The key lives server-side either way.
const TTS_URL = PROXY || 'http://localhost:5199/tts';

function pickMimeType() {
  const candidates = ['video/mp4;codecs=avc1', 'video/mp4', 'video/webm;codecs=vp9', 'video/webm'];
  for (const candidate of candidates) {
    if (typeof MediaRecorder !== 'undefined' && MediaRecorder.isTypeSupported(candidate)) {
      return candidate;
    }
  }
  return '';
}

// Deterministic encode (no real-time capture, so audio is glitch-free) needs the WebCodecs API.
function webCodecsSupported() {
  return (
    typeof VideoEncoder !== 'undefined' &&
    typeof AudioEncoder !== 'undefined' &&
    typeof VideoFrame !== 'undefined' &&
    typeof AudioData !== 'undefined'
  );
}

export function videoExportSupported() {
  if (webCodecsSupported()) return true;
  return typeof MediaRecorder !== 'undefined' && typeof HTMLCanvasElement.prototype.captureStream === 'function' && pickMimeType() !== '';
}

function easeOutCubic(t: number) {
  return 1 - Math.pow(1 - t, 3);
}

const SIGN_OFF = 'Follow GreaterNews. News you can trust.';

// A sign-off sentence the script already carries ("Follow GreaterNews.", "News you can trust.",
// "Follow GreaterNews for more updates.") — dropped, because SIGN_OFF is always added once at the end.
const SIGN_OFF_SENTENCE = /^(?:and\s+)?(?:(?:follow|stay with|subscribe to)\s+greater\s*news\b|news you can trust\b)/i;

export function stripSignOff(line: string) {
  // Sentence pieces re-join to the exact original text, so "U.S." or "$3.5m" survive the split.
  const pieces = line.match(/[^.!?]+[.!?]*\s*|[.!?]+\s*/g) ?? [];
  return pieces
    .filter((piece) => !SIGN_OFF_SENTENCE.test(piece.trim()))
    .join('')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

// The spoken close before the sign-off: a question that invites comments.
export const CLOSE_DEFAULT = 'What do you think? Tell us in the comments.';

/** One spoken piece and the slide it plays over (index in buildScenes order: 0 = the opening card,
 *  1..n = the beats, n+1 = the closing card; -1 = no matching slide). */
export type VoicePiece = { slide: number; text: string };

function sentence(line: string) {
  const text = line.replace(/\s+/g, ' ').replace(/[\s,;:–—-]+$/, '').trim();
  return !text || /[.!?…]["'”’)]*$/.test(text) ? text : `${text}.`;
}

export function closeLine(question?: string) {
  return sentence(stripSignOff((question ?? '').trim()) || CLOSE_DEFAULT);
}

// The spoken script, one piece per slide: the hook (or the headline) over the opening card → each
// narration line over its own slide (the on-screen beat lines when there's no narration) → a question
// for the comments and the sign-off over the closing card. Decoupling narration from the captions lets
// the voice tell the whole story while the slides stay short. The sign-off is said exactly once.
export function voicePieces(headline: string, scenes: string[], narration?: string[], hook?: string, question?: string): VoicePiece[] {
  const beats = scenes.map((beat) => beat.trim()).filter(Boolean).slice(0, 6).length; // as buildScenes
  const lines = (narration && narration.length ? narration : scenes).map((line) => sentence(stripSignOff(line.replace(/^\s*\[[^\]]*\]\s*/, ''))));
  const aligned = beats > 0 && lines.length === beats;
  const close = beats > 0 ? beats + 1 : 0;
  const pieces: VoicePiece[] = [{ slide: 0, text: sentence(hook?.trim() || headline) }];
  lines.forEach((line, i) => pieces.push({ slide: beats === 0 ? 0 : aligned ? i + 1 : -1, text: line }));
  pieces.push({ slide: close, text: closeLine(question) }, { slide: close, text: SIGN_OFF });
  return pieces.filter((piece) => piece.text);
}

export function voiceoverText(headline: string, scenes: string[], narration?: string[], hook?: string, question?: string) {
  return voicePieces(headline, scenes, narration, hook, question).map((piece) => piece.text).join(' ');
}

// Roughly how long a line takes to say: its length, with digits counting extra because the voice
// reads them out as words ("5,418" -> "five thousand four hundred and eighteen").
export function spokenWeight(line: string) {
  const text = line.replace(/^\s*\[[^\]]*\]\s*/, '');
  const digits = (text.match(/\d/g) ?? []).length;
  return Math.max(8, text.length + digits * 6);
}

// One word's share of its line's speaking time: its length, numbers longer, and a pause after
// punctuation (used only when the voice's own timing isn't available).
export function wordWeight(word: string) {
  const digits = (word.match(/\d/g) ?? []).length;
  const pause = /[.!?]$/.test(word) ? 6 : /[,;:]$/.test(word) ? 3 : 0;
  return word.length + 2 + digits * 6 + pause;
}

// Per-slide share of the voiceover, by how long its pieces take to say. null when a piece has no slide
// or a slide has no piece (then the timeline scales evenly instead).
export function sceneWeights(slideCount: number, pieces: VoicePiece[]) {
  if (pieces.some((piece) => piece.slide < 0 || piece.slide >= slideCount)) return null;
  const weights = new Array(slideCount).fill(0);
  pieces.forEach((piece) => {
    weights[piece.slide] += spokenWeight(piece.text);
  });
  return weights.every((w) => w > 0) ? weights : null;
}

type Voiceover = { buffer: AudioBuffer; starts: number[] | null };

// The recording from its first sound on, and how much silence was cut (ms).
function fromFirstSound(buffer: AudioBuffer): { buffer: AudioBuffer; cutMs: number } {
  const cutMs = leadingSilence(buffer.getChannelData(0), buffer.sampleRate);
  const skip = Math.round((cutMs / 1000) * buffer.sampleRate);
  if (!skip) return { buffer, cutMs: 0 };
  const cut = new AudioBuffer({ length: buffer.length - skip, numberOfChannels: buffer.numberOfChannels, sampleRate: buffer.sampleRate });
  for (let c = 0; c < buffer.numberOfChannels; c += 1) cut.copyToChannel(buffer.getChannelData(c).subarray(skip), c);
  return { buffer: cut, cutMs };
}

// Fetch narration and decode it to a 48k AudioBuffer. No live AudioContext needed — an
// OfflineAudioContext decodes and resamples, which also works in headless renders. The PC's voice
// helper also sends when each word starts (X-Word-Times, ms), so captions follow the real voice.
async function fetchVoiceover(voice: VideoVoice, text: string, voiceName?: string): Promise<Voiceover | null> {
  const nameParam = voiceName ? `&name=${encodeURIComponent(voiceName)}` : '';
  // The offline voice is made on this PC's processor: about real time, so ~50 s for a full narration.
  const limitMs = voice === 'kokoro' ? 240000 : 90000;
  const response = await proxyFetch(`${TTS_URL}?voice=${voice}${nameParam}&times=1&text=${encodeURIComponent(text)}`, { signal: AbortSignal.timeout(limitMs) });
  if (!response.ok) {
    throw new Error(`voice ${response.status}: ${(await response.text().catch(() => '')).slice(0, 160)}`);
  }
  let starts: number[] | null = null;
  try {
    const parsed: unknown = JSON.parse(response.headers.get('X-Word-Times') ?? 'null');
    if (Array.isArray(parsed) && parsed.every((n) => typeof n === 'number' && Number.isFinite(n))) starts = parsed as number[];
  } catch {
    starts = null;
  }
  const bytes = await response.arrayBuffer();
  const decodeCtx = new OfflineAudioContext(1, 1, AUDIO_SR);
  const { buffer, cutMs } = fromFirstSound(await decodeCtx.decodeAudioData(bytes));
  return { buffer, starts: starts && starts.map((ms) => Math.max(0, ms - cutMs)) };
}

// The voice as the timeline needs it: the audio, the pieces it says, each piece's spoken words, and
// when every spoken word starts (ms) — from the voice helper, else from the pauses in the audio.
export type VoiceTrack = { buffer: AudioBuffer; pieces: VoicePiece[]; spoken: string[][]; starts: number[] | null };

const LEAD_MS = 150; // a slide comes in just before its line is heard

// Each slide on screen exactly while its own words are spoken, and its captions timed word by word.
// false when there's no word timing (or it doesn't fit), so the caller falls back to estimates.
function fitToVoice(built: VideoScene[], voice: VoiceTrack): boolean {
  const { pieces, spoken, starts } = voice;
  const total = spoken.reduce((n, words) => n + words.length, 0);
  if (!starts || starts.length !== total || total === 0) return false;
  if (pieces.some((piece) => piece.slide < 0 || piece.slide >= built.length)) return false;
  const offsets: number[] = [];
  let acc = 0;
  spoken.forEach((words) => {
    offsets.push(acc);
    acc += words.length;
  });
  const firstPiece = built.map(() => -1);
  pieces.forEach((piece, i) => {
    if (firstPiece[piece.slide] < 0) firstPiece[piece.slide] = i;
  });
  if (firstPiece.some((i) => i < 0)) return false;
  const slideStart = built.map((_, s) => (s === 0 ? 0 : Math.max(0, starts[offsets[firstPiece[s]]] - LEAD_MS)));
  for (let s = 1; s < slideStart.length; s += 1) slideStart[s] = Math.max(slideStart[s], slideStart[s - 1] + 800);
  const end = Math.max(voice.buffer.duration * 1000 + TAIL_MS, slideStart[slideStart.length - 1] + 1800);
  built.forEach((scene, s) => {
    scene.durationMs = Math.round((s + 1 < built.length ? slideStart[s + 1] : end) - slideStart[s]);
  });
  pieces.forEach((piece, i) => {
    const scene = built[piece.slide];
    if (!scene.subRect) return; // the closing card shows its question in full instead
    const words = piece.text.split(/\s+/).filter(Boolean);
    const map = tokenMap(words, spoken[i]);
    const sub = scene.subtitle ?? (scene.subtitle = { words: [], starts: [] });
    words.forEach((word, k) => {
      sub.words.push(word);
      sub.starts.push(Math.max(0, starts[offsets[i] + (map[k] ?? 0)] - slideStart[piece.slide]));
    });
  });
  return true;
}

// Draw a scene bitmap with a push-in zoom (p within scene) and an x offset (slide transitions).
function drawScene(ctx: CanvasRenderingContext2D, bitmap: HTMLCanvasElement, width: number, height: number, p: number, zoom: number, offsetX: number) {
  const scale = 1 + zoom * easeOutCubic(Math.max(0, Math.min(1, p)));
  const drawnWidth = width * scale;
  const drawnHeight = height * scale;
  ctx.drawImage(bitmap, (width - drawnWidth) / 2 + offsetX, (height - drawnHeight) / 2, drawnWidth, drawnHeight);
}

// A clip beat: the current video frame, cover-fitted with the same push-in, then the text overlay.
function drawClipScene(ctx: CanvasRenderingContext2D, scene: VideoScene, width: number, height: number, p: number, zoom: number, offsetX: number) {
  const video = scene.clip!.video;
  const vw = video.videoWidth || width;
  const vh = video.videoHeight || height;
  const scale = Math.max(width / vw, height / vh) * (1 + zoom * easeOutCubic(Math.max(0, Math.min(1, p))));
  const dw = vw * scale;
  const dh = vh * scale;
  ctx.drawImage(video, (width - dw) / 2 + offsetX, (height - dh) / 2, dw, dh);
  ctx.drawImage(scene.bitmap, offsetX, 0, width, height);
}

// A story beat: backdrop (clips: their live frame, blurred, under the tint), the media frame with a
// slow push-in, then the text layer sliding in. (paint() draws the live caption, on top of any slide change.)
function drawBeat(ctx: CanvasRenderingContext2D, scene: VideoScene, width: number, height: number, localMs: number, zoom: number, offsetX: number) {
  const p = localMs / scene.durationMs;
  if (scene.clip && !scene.frame?.fade) { // edge-to-edge footage covers its own backdrop
    ctx.save();
    ctx.translate(offsetX, 0);
    drawBlurredCover(ctx, scene.clip.video, width, height);
    ctx.restore();
  }
  ctx.drawImage(scene.bitmap, offsetX, 0, width, height);
  // A long photo slide gets one quick punch-in halfway (an editor's cut), so a still doesn't go stale
  // for 10+ seconds. Footage moves by itself and is left alone.
  const punch = !scene.clip && scene.durationMs >= 6500 && zoom > 0
    ? 0.07 * easeOutCubic(Math.max(0, Math.min(1, (localMs - scene.durationMs / 2) / 260)))
    : 0;
  if (scene.frame) drawMediaFrame(ctx, scene.frame, p, zoom, offsetX, punch);
  drawOverlay(ctx, scene, height, localMs, offsetX);
}

function drawAny(ctx: CanvasRenderingContext2D, scene: VideoScene, width: number, height: number, localMs: number, zoom: number, offsetX: number) {
  if (scene.overlay) {
    drawBeat(ctx, scene, width, height, localMs, zoom, offsetX);
    return;
  }
  if (scene.opener && zoom > 0) { // the opening card: same design, living picture ('minimal' motion keeps it still)
    drawCard(scene.bitmap, { ...scene.opener.options, photoView: openerView(scene.opener, localMs, scene.durationMs) });
    ctx.drawImage(scene.bitmap, offsetX, 0, width, height);
  } else if (scene.clip) drawClipScene(ctx, scene, width, height, localMs / scene.durationMs, zoom, offsetX);
  else drawScene(ctx, scene.bitmap, width, height, localMs / scene.durationMs, zoom, offsetX);
  if (scene.words) {
    ctx.save();
    ctx.globalAlpha *= wordsAlpha(localMs);
    drawScene(ctx, scene.words, width, height, localMs / scene.durationMs, zoom, offsetX);
    ctx.restore();
  }
}

// Clip frames advance at 15fps (each needs a seek) — smooth enough for footage, half the seeks.
const CLIP_FPS = 15;

function seekTo(video: HTMLVideoElement, time: number): Promise<void> {
  if (Math.abs(video.currentTime - time) < 0.5 / CLIP_FPS) return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => {
      window.clearTimeout(timer);
      video.removeEventListener('seeked', done);
      resolve();
    };
    const timer = window.setTimeout(done, 1500); // never stall the export on a slow seek
    video.addEventListener('seeked', done);
    video.currentTime = time;
  });
}

// The clip a scene shows `localMs` in, if any, and how long it has been showing (the opener cuts to its
// footage midway).
function clipOn(scene: VideoScene, localMs: number): { clip: BeatClip; ms: number } | null {
  if (scene.opener?.clip) {
    const cut = openerCut(scene.durationMs);
    return cut !== null && localMs >= cut ? { clip: scene.opener.clip, ms: localMs - cut } : null;
  }
  return scene.clip ? { clip: scene.clip, ms: localMs } : null;
}

// Where in its clip that is: from the clip's start, looping if the beat outlasts it.
function clipTime({ video, start }: BeatClip, localMs: number) {
  const length = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : start + 30;
  const span = Math.max(0.5, length - start - 0.1);
  const t = Math.floor((localMs / 1000) * CLIP_FPS) / CLIP_FPS;
  return start + (t % span);
}

type Timeline = {
  width: number;
  height: number;
  built: VideoScene[];
  totalMs: number;
  stage: HTMLCanvasElement;
  paint: (elapsed: number) => void;
  /** Seek any clip visible at `elapsed` to the right frame (frame-exact export path). */
  prepare: (elapsed: number) => Promise<void>;
  /** Real-time path: play the visible clips, pause the rest. */
  playLive: (elapsed: number) => void;
};

// Build the scene list, stretch it to the narration length, and produce a paint(elapsed) fn shared
// by both encode paths. Keeps all the timing/transition logic in one place.
function buildTimeline(options: CardOptions, config: VideoConfig, voice: VoiceTrack | null): Timeline {
  const { width, height } = formatSizes[options.format];
  const scenes = config.scenes ?? [];
  const built = buildScenes(options, scenes, config.beatPhotos ?? [], closeLine(config.question), Boolean(config.hook?.trim()), config.openerClip ?? null);
  const style = MOTION[config.motion ?? 'subtle'];

  // Fit the scenes to the narration: each slide is on screen while ITS line is spoken (opening card =
  // the hook or headline, beat i = narration line i, closing card = the question + sign-off), timed
  // from the voice itself so pictures and captions match the words. Never capped: a 2.8x cap used to
  // cut every narration past ~71s off mid-sentence (Dec 2026).
  if (voice && built.length > 0 && !fitToVoice(built, voice)) {
    const voiceMs = voice.buffer.duration * 1000 + TAIL_MS;
    const weights = sceneWeights(built.length, voice.pieces);
    if (weights) {
      const sum = weights.reduce((a, b) => a + b, 0);
      built.forEach((scene, i) => {
        const floor = scene.kind === 'hero' ? 2200 : scene.kind === 'cta' ? 2400 : 2000;
        scene.durationMs = Math.max(floor, Math.round((voiceMs * weights[i]) / sum));
      });
      // Captions without word timing: spread over each slide by word length.
      voice.pieces.forEach((piece) => {
        const scene = built[piece.slide];
        if (!scene?.subRect) return;
        const words = piece.text.split(/\s+/).filter(Boolean);
        scene.subtitle = { words, starts: estimatedStarts(words.map(wordWeight), scene.durationMs) };
      });
    } else {
      const currentTotal = built.reduce((total, scene) => total + scene.durationMs, 0);
      const scale = Math.max(0.6, voiceMs / currentTotal);
      built.forEach((scene) => {
        scene.durationMs = Math.round(scene.durationMs * scale);
      });
    }
  } else if (!voice && config.readAlong && built.length > 0) {
    // The same script the voice would say (minus the spoken sign-off: the closing card shows
    // COMMENT · SHARE · FOLLOW), each piece timed for reading on its own slide.
    const pieces = voicePieces(options.headline, scenes, config.narration, config.hook, config.question)
      .filter((piece) => piece.text !== SIGN_OFF);
    if (pieces.every((piece) => piece.slide >= 0 && piece.slide < built.length)) {
      const words = built.map(() => [] as string[]);
      pieces.forEach((piece) => words[piece.slide].push(...piece.text.split(/\s+/).filter(Boolean)));
      built.forEach((scene, i) => {
        const floor = scene.kind === 'hero' ? 2600 : scene.kind === 'cta' ? 3200 : 2400;
        scene.durationMs = Math.max(floor, words[i].length * READ_MS_PER_WORD + 900);
        if (scene.subRect && words[i].length) {
          scene.subtitle = { words: words[i], starts: estimatedStarts(words[i].map(wordWeight), scene.durationMs) };
        }
      });
    }
  }

  shareOpenerClip(built); // the slide times are final now
  const starts: number[] = [];
  let acc = 0;
  for (const scene of built) {
    starts.push(acc);
    acc += scene.durationMs;
  }
  const totalMs = acc;

  const stage = document.createElement('canvas');
  stage.width = width;
  stage.height = height;
  const ctx = stage.getContext('2d');
  if (!ctx) {
    throw new Error('Could not create the video canvas.');
  }

  function locate(elapsed: number) {
    const clamped = Math.max(0, Math.min(elapsed, totalMs - 1));
    let index = built.length - 1;
    while (index > 0 && clamped < starts[index]) {
      index -= 1;
    }
    return { index, local: clamped - starts[index] };
  }

  // The scenes on screen at `elapsed`: the current one, plus the next during a transition.
  function visible(elapsed: number) {
    const { index, local } = locate(elapsed);
    const out: Array<{ scene: VideoScene; local: number }> = [{ scene: built[index], local }];
    const remaining = built[index].durationMs - local;
    if (index < built.length - 1 && style.transition !== 'cut' && remaining < style.transitionMs) {
      out.push({ scene: built[index + 1], local: 0 });
    }
    return out;
  }

  async function prepare(elapsed: number) {
    for (const { scene, local } of visible(elapsed)) {
      const on = clipOn(scene, local);
      if (on) await seekTo(on.clip.video, clipTime(on.clip, on.ms));
    }
  }

  function playLive(elapsed: number) {
    const on = visible(elapsed).map(({ scene, local }) => clipOn(scene, local)?.clip).filter((clip): clip is BeatClip => Boolean(clip));
    for (const scene of built) {
      const clip = scene.opener?.clip ?? scene.clip;
      if (!clip) continue;
      const { video } = clip;
      if (on.includes(clip) && video.paused) {
        video.currentTime = clip.start;
        void video.play().catch(() => undefined);
      } else if (!on.includes(clip) && !video.paused) {
        video.pause();
      }
    }
  }

  function paint(elapsed: number) {
    const { index, local } = locate(elapsed);
    const duration = built[index].durationMs;

    ctx!.fillStyle = '#000000';
    ctx!.fillRect(0, 0, width, height);

    const remaining = duration - local;
    const hasNext = index < built.length - 1;
    const inTransition = hasNext && style.transition !== 'cut' && remaining < style.transitionMs;
    const a = inTransition ? easeOutCubic((style.transitionMs - remaining) / style.transitionMs) : 0;

    if (inTransition && style.transition === 'slide') {
      drawAny(ctx!, built[index], width, height, local, style.zoom, -width * a);
      drawAny(ctx!, built[index + 1], width, height, 0, style.zoom, width * (1 - a));
    } else {
      drawAny(ctx!, built[index], width, height, local, style.zoom, 0);
      if (inTransition && style.transition === 'crossfade') {
        ctx!.save();
        ctx!.globalAlpha = a;
        drawAny(ctx!, built[index + 1], width, height, 0, style.zoom, 0);
        ctx!.restore();
      }
    }

    // The caption stays out of the fade between slides, which mixed the old one with the new one for half a second.
    ctx!.save();
    ctx!.globalAlpha = captionAlpha(built[index], inTransition ? built[index + 1] : null, a);
    drawSubtitle(ctx!, built[index], local, 0, options.accent ?? '#f3c457');
    ctx!.restore();

    // The video's ONE logo, fixed (it doesn't zoom or slide with the scenes). The closing card
    // carries a big mark of its own, so this one fades out as that card comes in.
    const onCta = built[index].kind === 'cta';
    const intoCta = inTransition && built[index + 1].kind === 'cta';
    drawBrandBug(ctx!, width, height, options.logo, onCta ? 0 : intoCta ? 1 - a : 1);
  }

  return { width, height, built, totalMs, stage, paint, prepare, playLive };
}

// Render music + narration into a single AudioBuffer, offline (faster than real-time, deterministic,
// and — crucially — not captured through MediaRecorder, so no ticking/glitches). Returns null when
// there's no audio at all.
// Fetch + decode a user music track (same-origin, so no CORS). Decodes on a dedicated
// OfflineAudioContext (like the voiceover path) — decoding on the live/render context can silently
// fail. Returns null on any failure. AudioBuffers are reusable across contexts at the same rate.
async function fetchMusic(url: string): Promise<AudioBuffer | null> {
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(30000) });
    if (!response.ok) {
      return null;
    }
    const decodeCtx = new OfflineAudioContext(1, 1, AUDIO_SR);
    return fromFirstSound(await decodeCtx.decodeAudioData(await response.arrayBuffer())).buffer;
  } catch {
    return null;
  }
}

async function renderAudioMix(sound: VideoSound, musicBuffer: AudioBuffer | null, voiceBuffer: AudioBuffer | null, totalMs: number): Promise<AudioBuffer | null> {
  const hasMusic = sound !== 'none' || !!musicBuffer;
  if (!hasMusic && !voiceBuffer) {
    return null;
  }
  const durSec = (totalMs + HOLD_MS) / 1000;
  const octx = new OfflineAudioContext(2, Math.ceil(durSec * AUDIO_SR), AUDIO_SR);

  if (hasMusic) {
    const master = octx.createGain();
    // Under the voice: about 14 dB below it (0.2 was ~18 dB, too faint to notice). Music on its own (the
    // music edition) plays at a normal listening level; 0.4 is kept for the generated bed.
    const level = voiceBuffer ? 0.3 : musicBuffer ? 0.9 : 0.4;
    master.gain.setValueAtTime(level * 0.3, 0); // heard from the first frame, full a moment later
    master.gain.linearRampToValueAtTime(level, 0.3);
    master.gain.setValueAtTime(level, Math.max(0.3, durSec - 1.2));
    master.gain.exponentialRampToValueAtTime(0.0001, durSec);
    master.connect(octx.destination);
    if (musicBuffer) {
      const source = octx.createBufferSource();
      source.buffer = musicBuffer;
      source.loop = true; // loop the track to fill the whole clip
      source.connect(master);
      source.start(0);
    } else {
      scheduleBed(octx as unknown as AudioContext, master, sound, durSec);
    }
  }

  if (voiceBuffer) {
    const source = octx.createBufferSource();
    source.buffer = voiceBuffer;
    source.connect(octx.destination);
    source.start(0);
  }

  return octx.startRendering();
}

// Preferred path: encode frames + audio deterministically with WebCodecs and mux to MP4. The audio
// track is written straight from the rendered buffer, so it can't pick up capture artifacts.
// Resolve when the encoder frees a queue slot (its 'dequeue' event), or on the next task tick.
// Neither is timer-based, so background-tab timer throttling can't slow the export.
function waitForDequeue(encoder: VideoEncoder): Promise<void> {
  return new Promise<void>((resolve) => {
    let settled = false;
    const done = () => {
      if (!settled) {
        settled = true;
        resolve();
      }
    };
    if ('ondequeue' in encoder) {
      encoder.addEventListener('dequeue', done, { once: true });
    }
    const channel = new MessageChannel(); // fallback tick (also covers a dequeue that already happened)
    channel.port1.onmessage = () => {
      if (!('ondequeue' in encoder)) done();
    };
    channel.port2.postMessage(null);
  });
}

async function encodeWithWebCodecs(timeline: Timeline, audioBuffer: AudioBuffer | null, onProgress?: (progress: number) => void): Promise<VideoExportResult> {
  const { width, height, totalMs, stage, paint, prepare } = timeline;

  // Pick an H.264 profile the encoder actually supports at this resolution.
  const avcCandidates = ['avc1.640028', 'avc1.4d0028', 'avc1.42e028', 'avc1.640033'];
  let videoCodec = '';
  for (const candidate of avcCandidates) {
    const support = await VideoEncoder.isConfigSupported({ codec: candidate, width, height, bitrate: VIDEO_BITRATE, framerate: FPS });
    if (support.supported) {
      videoCodec = candidate;
      break;
    }
  }
  if (!videoCodec) {
    throw new Error('No supported H.264 encoder configuration.');
  }

  // Pick an audio codec (AAC preferred for compatibility; opus as a fallback).
  let muxerAudioCodec: 'aac' | 'opus' | null = null;
  let audioEncoderCodec = '';
  if (audioBuffer) {
    for (const [muxName, encName] of [['aac', 'mp4a.40.2'], ['opus', 'opus']] as const) {
      const support = await AudioEncoder.isConfigSupported({ codec: encName, sampleRate: AUDIO_SR, numberOfChannels: 2, bitrate: AUDIO_BITRATE });
      if (support.supported) {
        muxerAudioCodec = muxName;
        audioEncoderCodec = encName;
        break;
      }
    }
    if (!muxerAudioCodec) {
      throw new Error('No supported audio encoder configuration.');
    }
  }

  const muxer = new Muxer({
    target: new ArrayBufferTarget(),
    video: { codec: 'avc', width, height, frameRate: FPS },
    audio: muxerAudioCodec ? { codec: muxerAudioCodec, numberOfChannels: 2, sampleRate: AUDIO_SR } : undefined,
    fastStart: 'in-memory',
  });

  let encodeError: unknown = null;
  const videoEncoder = new VideoEncoder({
    output: (chunk, meta) => muxer.addVideoChunk(chunk, meta),
    error: (err) => {
      encodeError = err;
    },
  });
  videoEncoder.configure({ codec: videoCodec, width, height, bitrate: VIDEO_BITRATE, framerate: FPS, latencyMode: 'quality' });

  let audioEncoder: AudioEncoder | null = null;
  if (muxerAudioCodec) {
    audioEncoder = new AudioEncoder({
      output: (chunk, meta) => muxer.addAudioChunk(chunk, meta),
      error: (err) => {
        encodeError = err;
      },
    });
    audioEncoder.configure({ codec: audioEncoderCodec, sampleRate: AUDIO_SR, numberOfChannels: 2, bitrate: AUDIO_BITRATE });
  }

  // Encode every frame from a freshly-painted canvas. Holds the final frame for HOLD_MS.
  const totalFrames = Math.max(1, Math.round(((totalMs + HOLD_MS) / 1000) * FPS));
  const frameDurUs = Math.round(1_000_000 / FPS);
  const audioWeight = muxerAudioCodec ? 0.9 : 1;
  for (let i = 0; i < totalFrames; i += 1) {
    if (encodeError) throw encodeError;
    const elapsed = (i * 1000) / FPS;
    const at = elapsed >= totalMs ? totalMs - 1 : elapsed;
    await prepare(at); // seek any news clip on screen to this frame (no-op for photo scenes)
    paint(at);
    const frame = new VideoFrame(stage, { timestamp: Math.round((i * 1_000_000) / FPS), duration: frameDurUs });
    videoEncoder.encode(frame, { keyFrame: i % FPS === 0 });
    frame.close();
    onProgress?.(Math.min(1, (i + 1) / totalFrames) * audioWeight);
    // Backpressure: let the encoder drain so VideoFrames don't pile up in memory. Wait on the encoder's
    // own 'dequeue' event (or a MessageChannel tick) — NOT setTimeout, which browsers throttle on
    // background/headless pages until a long encode crawls to a halt.
    if (videoEncoder.encodeQueueSize > 30) {
      while (videoEncoder.encodeQueueSize > 10 && !encodeError) {
        await waitForDequeue(videoEncoder);
      }
    }
  }

  // Encode the mixed audio in small blocks with monotonically increasing timestamps.
  if (muxerAudioCodec && audioBuffer && audioEncoder) {
    const sampleRate = audioBuffer.sampleRate;
    const ch0 = audioBuffer.getChannelData(0);
    const ch1 = audioBuffer.numberOfChannels > 1 ? audioBuffer.getChannelData(1) : ch0;
    const totalSamples = audioBuffer.length;
    const block = Math.round(sampleRate * 0.1); // ~100ms blocks
    for (let offset = 0; offset < totalSamples; offset += block) {
      if (encodeError) throw encodeError;
      const count = Math.min(block, totalSamples - offset);
      const planar = new Float32Array(count * 2); // f32-planar: [ch0…][ch1…]
      planar.set(ch0.subarray(offset, offset + count), 0);
      planar.set(ch1.subarray(offset, offset + count), count);
      const audioData = new AudioData({
        format: 'f32-planar',
        sampleRate,
        numberOfFrames: count,
        numberOfChannels: 2,
        timestamp: Math.round((offset / sampleRate) * 1_000_000),
        data: planar,
      });
      audioEncoder.encode(audioData);
      audioData.close();
    }
  }

  await videoEncoder.flush();
  if (audioEncoder) {
    await audioEncoder.flush();
  }
  if (encodeError) throw encodeError;
  muxer.finalize();
  videoEncoder.close();
  if (audioEncoder) audioEncoder.close();

  onProgress?.(1);
  const { buffer } = muxer.target as ArrayBufferTarget;
  return { blob: new Blob([buffer], { type: 'video/mp4' }), extension: 'mp4' };
}

// Fallback for browsers without WebCodecs: real-time canvas + Web Audio capture via MediaRecorder.
// Audio can pick up capture artifacts here, but it keeps export working everywhere.
async function exportViaMediaRecorder(
  timeline: Timeline,
  sound: VideoSound,
  musicBuffer: AudioBuffer | null,
  voiceBuffer: AudioBuffer | null,
  onProgress?: (progress: number) => void,
): Promise<VideoExportResult> {
  const mimeType = pickMimeType();
  if (!mimeType) {
    throw new Error('This browser cannot record video from a canvas.');
  }
  const { totalMs, stage, paint, playLive, built } = timeline;
  const hasMusic = sound !== 'none' || !!musicBuffer;

  let audioCtx: AudioContext | null = null;
  if ((hasMusic || voiceBuffer) && typeof AudioContext !== 'undefined') {
    try {
      audioCtx = new AudioContext();
      if (audioCtx.state === 'suspended') {
        await audioCtx.resume();
      }
    } catch {
      audioCtx = null;
    }
  }

  paint(0);
  const videoStream = stage.captureStream(FPS);
  let recordStream: MediaStream = videoStream;

  if (audioCtx && (hasMusic || voiceBuffer)) {
    const dest = audioCtx.createMediaStreamDestination();
    const now = audioCtx.currentTime;
    const fullSeconds = (totalMs + HOLD_MS) / 1000;

    if (hasMusic) {
      const master = audioCtx.createGain();
      const level = voiceBuffer ? 0.3 : musicBuffer ? 0.9 : 0.4; // same levels as renderAudioMix
      master.gain.setValueAtTime(level * 0.3, now);
      master.gain.linearRampToValueAtTime(level, now + 0.3);
      master.gain.setValueAtTime(level, now + Math.max(0.3, fullSeconds - 1.2));
      master.gain.exponentialRampToValueAtTime(0.0001, now + fullSeconds);
      master.connect(dest);
      if (musicBuffer) {
        const source = audioCtx.createBufferSource();
        source.buffer = musicBuffer;
        source.loop = true;
        source.connect(master);
        source.start(now);
      } else {
        scheduleBed(audioCtx, master, sound, fullSeconds);
      }
    }

    if (voiceBuffer) {
      const source = audioCtx.createBufferSource();
      source.buffer = voiceBuffer;
      source.connect(dest);
      source.start(now);
    }

    recordStream = new MediaStream([...videoStream.getVideoTracks(), ...dest.stream.getAudioTracks()]);
  }

  const recorder = new MediaRecorder(recordStream, { mimeType, videoBitsPerSecond: VIDEO_BITRATE, audioBitsPerSecond: AUDIO_BITRATE });
  const chunks: Blob[] = [];
  recorder.ondataavailable = (event) => {
    if (event.data.size > 0) {
      chunks.push(event.data);
    }
  };
  const stopped = new Promise<Blob>((resolve) => {
    recorder.onstop = () => resolve(new Blob(chunks, { type: mimeType.split(';')[0] }));
  });

  recorder.start();
  const start = performance.now();

  await new Promise<void>((resolve) => {
    function tick(now: number) {
      const elapsed = now - start;
      playLive(elapsed); // real-time path: news clips simply play while their beat is on screen
      paint(elapsed);
      onProgress?.(Math.min(1, elapsed / totalMs));
      if (elapsed < totalMs) {
        requestAnimationFrame(tick);
      } else {
        resolve();
      }
    }
    requestAnimationFrame(tick);
  });

  paint(totalMs - 1);
  await new Promise((resolve) => window.setTimeout(resolve, HOLD_MS));
  recorder.stop();
  built.forEach((scene) => scene.clip?.video.pause());

  const blob = await stopped;
  if (audioCtx) {
    void audioCtx.close();
  }
  return { blob, extension: mimeType.includes('mp4') ? 'mp4' : 'webm' };
}

// Renders a card into a short video. Empty scenes → single-hero clip; with beats → hero → beats →
// close. motion sets zoom/transition; sound adds a music bed; voice (via the TTS proxy) adds
// narration, stretches the video to the narration length, and ducks music. Encodes with WebCodecs
// when available (deterministic, glitch-free audio), falling back to MediaRecorder otherwise.
export async function exportCardVideo(
  options: CardOptions,
  config: VideoConfig = {},
  onProgress?: (progress: number) => void,
): Promise<VideoExportResult> {
  const scenes = config.scenes ?? [];
  const sound = config.sound ?? 'none';
  const voice = config.voice ?? 'none';

  let track: VoiceTrack | null = null;
  let voiceError = '';
  if (voice !== 'none') {
    try {
      const pieces = voicePieces(options.headline, scenes, config.narration, config.hook, config.question);
      const spoken = pieces.map((piece) => speakable(piece.text).split(/\s+/).filter(Boolean));
      const got = await fetchVoiceover(voice, spoken.map((words) => words.join(' ')).join(' '), config.voiceName);
      if (got) {
        voiceError = '';
        const total = spoken.reduce((n, words) => n + words.length, 0);
        const starts = got.starts && got.starts.length === total
          ? got.starts
          : pauseStarts(got.buffer.getChannelData(0), got.buffer.sampleRate, spoken);
        track = { buffer: got.buffer, pieces, spoken, starts };
      }
    } catch (error) {
      track = null;
      voiceError = String(error);
    }
  }
  // Automatic renders never ship a silent video (Dec 21: a rate-limited voice gave a 19 s, captionless
  // video with no sound); the caller posts the card image instead. The studio still allows it.
  if (config.requireVoice && voice !== 'none' && !track) throw new Error(`no voiceover — ${voiceError || 'voice failed'}`);
  const voiceBuffer = track?.buffer ?? null;

  // Decode a user music track (if any) upfront — before the render context exists — mirroring the
  // voice path, so we never hold two audio contexts open at once.
  let musicBuffer: AudioBuffer | null = null;
  if (config.musicUrl) {
    musicBuffer = await fetchMusic(config.musicUrl);
  }

  const timeline = buildTimeline(options, config, track);

  if (webCodecsSupported()) {
    try {
      const audioBuffer = await renderAudioMix(sound, musicBuffer, voiceBuffer, timeline.totalMs);
      return await encodeWithWebCodecs(timeline, audioBuffer, onProgress);
    } catch (err) {
      // Any WebCodecs failure (unsupported config, encoder error) falls back to the capture path.
      console.warn('WebCodecs export failed; falling back to MediaRecorder.', err);
    }
  }

  return exportViaMediaRecorder(timeline, sound, musicBuffer, voiceBuffer, onProgress);
}
