import type { CardOptions } from './cardEngine';
import { formatSizes } from './cardEngine';
import { speakable } from './speakable';
import { buildScenes, drawBlurredCover, drawBrandBug, drawMediaFrame, drawOverlay, drawSubtitle } from './videoScenes';
import type { BeatMedia, VideoScene } from './videoScenes';
import { scheduleBed } from './videoAudio';
import type { VideoSound } from './videoAudio';
import { Muxer, ArrayBufferTarget } from 'mp4-muxer';

export type { VideoSound } from './videoAudio';

export type VideoExportResult = {
  blob: Blob;
  extension: 'mp4' | 'webm';
};

export type VideoMotion = 'subtle' | 'dynamic' | 'minimal';
export type VideoVoice = 'none' | 'google' | 'elevenlabs' | 'groq';

export type VideoConfig = {
  scenes?: string[];
  narration?: string[];
  beatPhotos?: BeatMedia[]; // a photo or a real news clip per beat (see newsClips.ts)
  motion?: VideoMotion;
  sound?: VideoSound;
  musicUrl?: string; // a user-provided music track (overrides the synth bed when set)
  voice?: VideoVoice;
  voiceName?: string; // specific voice within the engine (e.g. a Groq/Orpheus voice)
};

type MotionSpec = { zoom: number; transition: 'crossfade' | 'slide' | 'cut'; transitionMs: number };

const MOTION: Record<VideoMotion, MotionSpec> = {
  subtle: { zoom: 0.035, transition: 'crossfade', transitionMs: 450 },
  dynamic: { zoom: 0.07, transition: 'slide', transitionMs: 380 },
  minimal: { zoom: 0, transition: 'cut', transitionMs: 0 },
};

const HOLD_MS = 500;
const FPS = 30;
const AUDIO_SR = 48000; // encode audio at 48k so AAC/opus is universally compatible
const VIDEO_BITRATE = 8_000_000;
const AUDIO_BITRATE = 192_000;
// Voiceover endpoint: the hosted Cloudflare proxy when set (works on any device), otherwise the
// local resolver (scripts/resolver.py) for desktop use. The key lives server-side either way.
const TTS_URL = import.meta.env.VITE_TTS_PROXY_URL || 'http://localhost:5199/tts';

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

// The spoken script: headline (hook) → the fuller narration if provided, otherwise the on-screen
// beat lines (labels stripped) → close. Decoupling narration from the captions lets the voice tell
// the whole story while the slides stay short and readable. The close is said exactly once.
export function voiceoverText(headline: string, scenes: string[], narration?: string[]) {
  const spoken = (narration && narration.length ? narration : scenes)
    .map((line) => stripSignOff(line.replace(/^\s*\[[^\]]*\]\s*/, '')))
    .filter(Boolean);
  return [headline.trim(), ...spoken]
    .filter(Boolean)
    .map((line) => line.replace(/[.!?]*\s*$/, ''))
    .concat(SIGN_OFF)
    .join('. ');
}

// Roughly how long a line takes to say: its length, with digits counting extra because the voice
// reads them out as words ("5,418" -> "five thousand four hundred and eighteen").
export function spokenWeight(line: string) {
  const text = line.replace(/^\s*\[[^\]]*\]\s*/, '');
  const digits = (text.match(/\d/g) ?? []).length;
  return Math.max(8, text.length + digits * 6);
}

// One word's share of its line's speaking time: its length, numbers longer, and a pause after
// punctuation (so subtitles stay with the voice).
export function wordWeight(word: string) {
  const digits = (word.match(/\d/g) ?? []).length;
  const pause = /[.!?]$/.test(word) ? 6 : /[,;:]$/.test(word) ? 3 : 0;
  return word.length + 2 + digits * 6 + pause;
}

// Per-scene share of the voiceover, in scene order (hero, beats..., close). null when the scenes and
// the spoken lines don't line up one-to-one (then the timeline scales evenly instead).
export function sceneWeights(built: Array<{ kind: string }>, headline: string, scenes: string[], narration?: string[]) {
  const lines = (narration && narration.length ? narration : scenes).map((line) => stripSignOff(line.replace(/^\s*\[[^\]]*\]\s*/, '')));
  const beats = built.filter((scene) => scene.kind !== 'hero' && scene.kind !== 'cta').length;
  if (beats === 0 || beats !== lines.length) return null;
  let beat = 0;
  return built.map((scene) => {
    if (scene.kind === 'hero') return spokenWeight(headline);
    if (scene.kind === 'cta') return spokenWeight(SIGN_OFF);
    return spokenWeight(lines[beat++] ?? '');
  });
}

// Fetch narration and decode it to a 48k AudioBuffer. No live AudioContext needed — an
// OfflineAudioContext decodes and resamples, which also works in headless renders.
async function fetchVoiceover(voice: VideoVoice, text: string, voiceName?: string): Promise<AudioBuffer | null> {
  const nameParam = voiceName ? `&name=${encodeURIComponent(voiceName)}` : '';
  const response = await fetch(`${TTS_URL}?voice=${voice}${nameParam}&text=${encodeURIComponent(text)}`, { signal: AbortSignal.timeout(60000) });
  if (!response.ok) {
    return null;
  }
  const bytes = await response.arrayBuffer();
  const decodeCtx = new OfflineAudioContext(1, 1, AUDIO_SR);
  return decodeCtx.decodeAudioData(bytes);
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
// slow push-in, then the text layer sliding in.
function drawBeat(ctx: CanvasRenderingContext2D, scene: VideoScene, width: number, height: number, localMs: number, zoom: number, offsetX: number, accent: string) {
  const p = localMs / scene.durationMs;
  if (scene.clip) {
    ctx.save();
    ctx.translate(offsetX, 0);
    drawBlurredCover(ctx, scene.clip.video, width, height);
    ctx.restore();
  }
  ctx.drawImage(scene.bitmap, offsetX, 0, width, height);
  if (scene.frame) drawMediaFrame(ctx, scene.frame, p, zoom, offsetX);
  drawOverlay(ctx, scene, height, localMs, offsetX);
  drawSubtitle(ctx, scene, localMs, offsetX, accent);
}

function drawAny(ctx: CanvasRenderingContext2D, scene: VideoScene, width: number, height: number, localMs: number, zoom: number, offsetX: number, accent = '#f3c457') {
  if (scene.overlay) drawBeat(ctx, scene, width, height, localMs, zoom, offsetX, accent);
  else if (scene.clip) drawClipScene(ctx, scene, width, height, localMs / scene.durationMs, zoom, offsetX);
  else drawScene(ctx, scene.bitmap, width, height, localMs / scene.durationMs, zoom, offsetX);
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

// Where in its clip a scene is `localMs` in: from the clip's start, looping if the beat outlasts it.
function clipTime(scene: VideoScene, localMs: number) {
  const { video, start } = scene.clip!;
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
function buildTimeline(options: CardOptions, config: VideoConfig, voiceBuffer: AudioBuffer | null): Timeline {
  const { width, height } = formatSizes[options.format];
  const scenes = config.scenes ?? [];
  const built = buildScenes(options, scenes, config.beatPhotos ?? []);
  const style = MOTION[config.motion ?? 'subtle'];

  // Fit the scenes to the narration. Each slide is on screen while ITS line is spoken (hero = the
  // headline hook, beat i = narration line i, close = the sign-off), so pictures match the words.
  // Never capped: the 2.8x cap used to cut every narration past ~71s off mid-sentence (Dec 2026).
  if (voiceBuffer && built.length > 0) {
    const voiceMs = voiceBuffer.duration * 1000 + 900;
    const weights = sceneWeights(built, options.headline, scenes, config.narration);
    if (weights) {
      const sum = weights.reduce((a, b) => a + b, 0);
      built.forEach((scene, i) => {
        const floor = scene.kind === 'hero' ? 2200 : scene.kind === 'cta' ? 2400 : 2000;
        scene.durationMs = Math.max(floor, Math.round((voiceMs * weights[i]) / sum));
      });
    } else {
      const currentTotal = built.reduce((total, scene) => total + scene.durationMs, 0);
      const scale = Math.max(0.6, voiceMs / currentTotal);
      built.forEach((scene) => {
        scene.durationMs = Math.round(scene.durationMs * scale);
      });
    }
  }

  // Live subtitles: each slide shows the words of its own narration line as they're spoken.
  if (voiceBuffer && config.narration?.length) {
    const lines = config.narration.map((line) => stripSignOff(line.replace(/^\s*\[[^\]]*\]\s*/, '')));
    const beats = built.filter((scene) => scene.kind !== 'hero' && scene.kind !== 'cta');
    if (lines.length === beats.length) {
      beats.forEach((scene, i) => {
        const words = lines[i].split(/\s+/).filter(Boolean);
        scene.subtitle = { words, weights: words.map(wordWeight) };
      });
    }
  }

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
      if (scene.clip) await seekTo(scene.clip.video, clipTime(scene, local));
    }
  }

  function playLive(elapsed: number) {
    const on = new Set(visible(elapsed).filter((v) => v.scene.clip).map((v) => v.scene));
    for (const scene of built) {
      if (!scene.clip) continue;
      const video = scene.clip.video;
      if (on.has(scene) && video.paused) {
        video.currentTime = scene.clip.start;
        void video.play().catch(() => undefined);
      } else if (!on.has(scene) && !video.paused) {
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
      drawAny(ctx!, built[index], width, height, local, style.zoom, -width * a, options.accent);
      drawAny(ctx!, built[index + 1], width, height, 0, style.zoom, width * (1 - a), options.accent);
    } else {
      drawAny(ctx!, built[index], width, height, local, style.zoom, 0, options.accent);
      if (inTransition && style.transition === 'crossfade') {
        ctx!.save();
        ctx!.globalAlpha = a;
        drawAny(ctx!, built[index + 1], width, height, 0, style.zoom, 0, options.accent);
        ctx!.restore();
      }
    }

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
    return await decodeCtx.decodeAudioData(await response.arrayBuffer());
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
    const level = voiceBuffer ? 0.2 : 0.4; // duck music under narration, but keep it present to fill pauses
    master.gain.setValueAtTime(0.0001, 0);
    master.gain.exponentialRampToValueAtTime(level, 0.6);
    master.gain.setValueAtTime(level, Math.max(0.6, durSec - 1.2));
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
    source.start(0.2);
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
      const level = voiceBuffer ? 0.2 : 0.4;
      master.gain.setValueAtTime(0.0001, now);
      master.gain.exponentialRampToValueAtTime(level, now + 0.6);
      master.gain.setValueAtTime(level, now + Math.max(0.6, fullSeconds - 1.2));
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
      source.start(now + 0.2);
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

  let voiceBuffer: AudioBuffer | null = null;
  if (voice !== 'none') {
    try {
      voiceBuffer = await fetchVoiceover(voice, speakable(voiceoverText(options.headline, scenes, config.narration)), config.voiceName);
    } catch {
      voiceBuffer = null;
    }
  }

  // Decode a user music track (if any) upfront — before the render context exists — mirroring the
  // voice path, so we never hold two audio contexts open at once.
  let musicBuffer: AudioBuffer | null = null;
  if (config.musicUrl) {
    musicBuffer = await fetchMusic(config.musicUrl);
  }

  const timeline = buildTimeline(options, config, voiceBuffer);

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
