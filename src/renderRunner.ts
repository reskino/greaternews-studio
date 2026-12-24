// Headless batch renderer: fetches a card spec from the local render server,
// draws every card in every requested size, records the videos, and POSTs the
// files back to the server. Driven by scripts/render_assets.py.
import type { BeatLayout, CardFormat, CardOptions, CardStyle, CardTemplate, ChipLabel } from './cardEngine';
import { drawCard, formatSizes, pointsFromScenes, rotationFor } from './cardEngine';
import { fetchArticleImage } from './article';
import { extractEntities, findBestPhoto, loadImage, loadImageWithProxyFallback, neutralJusticeQuery, photoKey } from './imageSearch';
import { exportCardVideo, videoExportSupported } from './videoExport';
import type { VideoSound } from './videoExport';
import { findBestClip, loadClipVideo } from './newsClips';
import { isBeatClip } from './videoScenes';
import { trackForMood } from './music';
import type { MusicTrack } from './music';
import type { BeatClip, BeatMedia } from './videoScenes';

const SERVER = 'http://localhost:5198';

// Stock b-roll for a video slide, via the PC voice helper (it downloads from Pexels once and serves the
// file with CORS + byte ranges, so the canvas stays clean and the clip can seek).
const HELPER = 'http://127.0.0.1:5199';
// `used`: the stock clips this video already shows (no clip twice in one video); the pick is added.
async function stockClip(query: string, line: string, used: Set<string>): Promise<BeatClip | null> {
  const request = `${HELPER}/stockclip?q=${encodeURIComponent(query)}&line=${encodeURIComponent(line.slice(0, 400))}` +
    `&exclude=${encodeURIComponent([...used].join(','))}`;
  const response = await fetch(request, { signal: AbortSignal.timeout(80_000) }).catch(() => null);
  if (!response?.ok) return null;
  const { url, label, id } = (await response.json()) as { url?: string; label?: string; id?: string };
  if (!url) return null;
  const video = await loadClipVideo(url).catch(() => null);
  if (!video) return null;
  if (id) used.add(String(id));
  return { video, label: label || 'Pexels stock', start: 0 };
}

// The owner's own footage (footage/ on the PC, named for what it shows): real video of the story,
// used ahead of every other picture when its name matches the slide. Same helper, same clip format.
async function ownClip(query: string, line: string, used: Set<string>): Promise<BeatClip | null> {
  const request = `${HELPER}/ownclip?q=${encodeURIComponent(query)}&line=${encodeURIComponent(line.slice(0, 400))}` +
    `&exclude=${encodeURIComponent([...used].join(','))}`;
  const response = await fetch(request, { signal: AbortSignal.timeout(150_000) }).catch(() => null);
  if (!response?.ok) return null;
  const { url, label, id } = (await response.json()) as { url?: string; label?: string; id?: string };
  if (!url) return null;
  const video = await loadClipVideo(url).catch(() => null);
  if (!video) return null;
  if (id) used.add(String(id));
  return { video, label: label || 'GreaterNews footage', start: 0, credit: label || 'GreaterNews footage' };
}

// The real music tracks in public/music/ (tracks.json with a "mood" per track), read once per render.
let tracksCache: Promise<MusicTrack[]> | null = null;
function serverTracks(): Promise<MusicTrack[]> {
  tracksCache ??= fetch(`${SERVER}/music/tracks.json`, { cache: 'no-cache' })
    .then((r) => (r.ok ? r.json() : []))
    .then((raw: Array<{ file?: string; label?: string; mood?: string; credit?: string }>) =>
      (Array.isArray(raw) ? raw : [])
        .filter((t) => t && t.file)
        .map((t) => ({ id: `track:${t.file}`, label: String(t.label || t.file), url: `${SERVER}/music/${t.file}`, mood: t.mood, credit: t.credit })))
    .catch(() => []);
  return tracksCache;
}

type CardSpec = {
  slug: string;
  template?: CardTemplate;
  headline?: string;
  subline?: string;
  highlight?: string;
  attribution?: string;
  chip?: ChipLabel;
  statValue?: string;
  postHandle?: string;
  postMeta?: string;
  footer?: string;
  handle?: string;
  accent?: string;
  dim?: number;
  // Missing = the run's rotation (rotationFor): neighbouring posts get different looks.
  cardStyle?: CardStyle;
  videoLayout?: BeatLayout;
  headlineShift?: number;
  photoUrl?: string | null;
  articleUrl?: string | null;
  photoQuery?: string | null;
  // More photo subjects to try, in order, when photoUrl / articleUrl / photoQuery all fail — written
  // by the supervisor's repair pass (scripts/supervisor.py) before it re-renders a photo-less card.
  photoFallbacks?: string[];
  formats?: CardFormat[];
  video?: boolean;
  scenes?: string[];
  narration?: string[];
  hook?: string; // spoken opener over the headline card
  question?: string; // spoken close that invites comments
  // 2-3 key points ("[LABEL] short fact") shown under the text where the card would look empty.
  points?: string[];
  photoQueries?: (string | null)[];
  brollQueries?: string[]; // per scene: a generic stock-VIDEO subject for slides with no fitting photo
  clips?: boolean; // false = never use news clips for this card's beats (photos only)
  motion?: 'subtle' | 'dynamic' | 'minimal';
  sound?: VideoSound;
  music?: string; // a track in public/music/ (file name) or a full URL — overrides the synth bed
  voice?: 'none' | 'google' | 'elevenlabs' | 'groq' | 'kokoro';
  voiceName?: string;
};

type RenderSpec = {
  date: string;
  cards: CardSpec[];
};

// Headless batch rendering: no network request may hang forever. Any fetch without its own signal
// gets a 90s limit (voiceover + uploads can be slowish), so one silent server can't stall every card
// after it — which is what froze both render runs on 2026-11-26.
const nativeFetch = window.fetch.bind(window);
window.fetch = (input: RequestInfo | URL, init: RequestInit = {}) =>
  nativeFetch(input, init.signal ? init : { ...init, signal: AbortSignal.timeout(90_000) });

const logElement = document.getElementById('log') as HTMLElement;

function log(message: string, cls = '') {
  const line = document.createElement('div');
  line.textContent = message;
  if (cls) {
    line.className = cls;
  }
  logElement.appendChild(line);
  // Mirror to render_assets.py's console (→ the run logs): the headless page's DOM is invisible.
  void fetch(`${SERVER}/log`, { method: 'POST', body: `${new Date().toISOString().slice(11, 19)} ${message}` }).catch(() => undefined);
}

async function upload(name: string, blob: Blob) {
  const response = await fetch(`${SERVER}/save?name=${encodeURIComponent(name)}`, { method: 'POST', body: blob });
  if (!response.ok) {
    throw new Error(`Upload failed: HTTP ${response.status}`);
  }
}

function canvasToBlob(canvas: HTMLCanvasElement) {
  return new Promise<Blob | null>((resolve) => canvas.toBlob((blob) => resolve(blob), 'image/png'));
}

// Article photos through the local render server (scripts/render_assets.py fetches the page and the
// image itself) — the public CORS proxy alone timed out so often that three cards in one week went
// out with no photo. The proxy path stays as the second try.
async function articleImageUrl(url: string): Promise<string | null> {
  try {
    const response = await fetch(`${SERVER}/og?url=${encodeURIComponent(url)}`, { signal: AbortSignal.timeout(25_000) });
    if (response.ok) {
      const found = (await response.json()) as { image?: string | null };
      if (found.image) return found.image;
    }
  } catch {
    // fall through to the proxy
  }
  return fetchArticleImage(url).catch(() => null);
}

async function loadRemoteImage(url: string) {
  try {
    return await loadImage(`${SERVER}/img?url=${encodeURIComponent(url)}`, true, 30_000);
  } catch {
    return loadImageWithProxyFallback(url);
  }
}

// What the renderer did for each card — read by the supervisor (scripts/supervisor.py) before
// anything is scheduled: where the photo came from (or that there is none), each beat's media.
type PhotoSource = 'photoUrl' | 'justice' | 'article' | 'search' | 'fallback' | 'none';
type RenderReport = {
  slug: string;
  photo: { source: PhotoSource; query?: string; credit: string; url?: string };
  beats: Array<{ query: string; kind: 'clip' | 'photo' | 'broll' | 'none'; credit?: string; url?: string; repeat?: boolean }>;
  files: string[];
  errors: string[];
  look?: string; // the card style and slide layout this card was drawn with
  music?: { file: string; credit: string }; // the bed under the voice, and the credit its licence asks for
  edition?: 'music'; // no voice: read-along captions over the music (the supervisor skips the voice check)
  voiceError?: string; // why the voice failed, for the run report
  backupVoice?: 'kokoro'; // the card's own voice failed and the PC's offline voice read it instead
};

// One stuck video (headless MediaRecorder can wedge) must never block the rest of the batch.
function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return Promise.race([
    promise,
    new Promise<T>((_, reject) => window.setTimeout(() => reject(new Error(`timed out after ${Math.round(ms / 1000)}s`)), ms)),
  ]);
}

async function run() {
  let rendered = 0;
  let failed = 0;

  try {
    await Promise.all([
      document.fonts.load("800 67px Poppins"),
      document.fonts.load("700 30px Poppins"),
      document.fonts.load("600 45px Poppins"),
      document.fonts.load("500 23px Poppins"),
    ]);

    const specResponse = await fetch(`${SERVER}/cards.json`);
    if (!specResponse.ok) {
      throw new Error(`Could not fetch card spec: HTTP ${specResponse.status}`);
    }
    const spec = (await specResponse.json()) as RenderSpec;
    log(`Spec loaded: ${spec.cards.length} cards for ${spec.date}`);

    let logo: HTMLImageElement | null = null;
    try {
      logo = await loadImage(`${import.meta.env.BASE_URL}logo.png`, false);
    } catch {
      log('Logo not found — using monogram fallback');
    }

    for (const [cardIndex, card] of spec.cards.entries()) {
      let photo: HTMLImageElement | null = null;
      let photoCredit = '';
      const report: RenderReport = { slug: card.slug, photo: { source: 'none', credit: '' }, beats: [], files: [], errors: [] };

      if (card.photoUrl) {
        try {
          photo = await loadRemoteImage(card.photoUrl);
          report.photo = { source: 'photoUrl', credit: '', url: card.photoUrl };
        } catch {
          log(`${card.slug}: photo failed to load, rendering without it`, 'err');
        }
      }

      // Sensitive crime/court/tragedy story: use neutral justice imagery (gavel/courthouse), never
      // the people involved — overrides articleUrl/photoQuery unless an explicit photoUrl was given.
      const justiceQuery = neutralJusticeQuery(card.headline ?? '');
      if (!photo && justiceQuery) {
        const best = await withTimeout(findBestPhoto(justiceQuery), 45_000).catch(() => null);
        if (best) {
          photo = best.image;
          photoCredit = best.credit;
          report.photo = { source: 'justice', query: justiceQuery, credit: best.credit, url: best.url };
          log(`${card.slug}: sensitive story — neutral justice image (${best.credit})`, 'ok');
        }
      }

      // Source-article image (outlet's own photo, credited to the outlet).
      if (!photo && card.articleUrl) {
        try {
          const ogImage = await articleImageUrl(card.articleUrl);
          if (ogImage) {
            photo = await loadRemoteImage(ogImage);
            const host = new URL(card.articleUrl).hostname.replace(/^www\./, '');
            photoCredit = `Photo: via ${host}`;
            report.photo = { source: 'article', credit: photoCredit, url: ogImage };
            log(`${card.slug}: source image from ${host}`, 'ok');
          } else {
            log(`${card.slug}: article has no preview image — trying photoQuery`);
          }
        } catch {
          log(`${card.slug}: source image failed — trying photoQuery`, 'err');
        }
      }

      // Licensed auto-photo fallback: Wikipedia/Commons first, credit stamped on the card.
      if (!photo && card.photoQuery) {
        const best = await withTimeout(findBestPhoto(card.photoQuery), 45_000).catch(() => null);
        if (best) {
          photo = best.image;
          photoCredit = best.credit;
          report.photo = { source: 'search', query: card.photoQuery, credit: best.credit, url: best.url };
          log(`${card.slug}: photo via "${card.photoQuery}" — ${best.credit}`, 'ok');
        } else {
          log(`${card.slug}: no licensed photo found for "${card.photoQuery}" — trying other subjects`, 'err');
        }
      }

      // Never settle for the placeholder while there are other subjects to try: the supervisor's
      // photoFallbacks first, then the names in the headline. A card deliberately left without a
      // photo subject (photoQuery null = sensitive story) only uses the supervisor's safe fallbacks.
      if (!photo) {
        const tried = new Set([card.photoQuery ?? '', justiceQuery ?? ''].map((q) => q.toLowerCase()).filter(Boolean));
        const fromHeadline = card.photoQuery && !justiceQuery ? extractEntities(card.headline ?? '') : [];
        const extra = [...(card.photoFallbacks ?? []), ...fromHeadline].filter((q) => {
          const key = q.trim().toLowerCase();
          if (!key || tried.has(key)) return false;
          tried.add(key);
          return true;
        });
        for (const query of extra.slice(0, 5)) {
          const best = await withTimeout(findBestPhoto(query), 45_000).catch(() => null);
          if (best) {
            photo = best.image;
            photoCredit = best.credit;
            report.photo = { source: 'fallback', query, credit: best.credit, url: best.url };
            log(`${card.slug}: photo via fallback "${query}" — ${best.credit}`, 'ok');
            break;
          }
        }
        if (!photo) {
          log(`${card.slug}: NO PHOTO — placeholder used (the supervisor will hold or repair this card)`, 'err');
        }
      }

      const options: CardOptions = {
        template: card.template ?? 'headline',
        format: 'portrait',
        photo,
        logo,
        headline: card.headline ?? '',
        subline: card.subline ?? '',
        highlight: card.highlight ?? '',
        attribution: card.attribution ?? '',
        chip: card.chip ?? 'UPDATE',
        statValue: card.statValue ?? '',
        postHandle: card.postHandle ?? '',
        postMeta: card.postMeta ?? '',
        footer: [card.footer ?? '', photoCredit].filter(Boolean).join('  ·  '),
        handle: card.handle ?? '@GreaterNews · News You Can Trust',
        accent: card.accent ?? '#f3c457',
        // Writers give dim on a 0.3 (normal) to 0.6 (sombre) scale. The text sits on the panel under the
        // photo, so the photo itself needs little darkening: owner, Dec 24, "it makes the cards a little
        // dark". 0.3 -> 0.06, 0.4 -> 0.12, 0.5 -> 0.18, 0.6 and up -> 0.22.
        dim: Math.min(0.22, Math.max(0, ((card.dim ?? 0.3) - 0.2) * 0.6)),
        headlineShift: card.headlineShift ?? 0,
        style: card.cardStyle ?? rotationFor(spec.date, cardIndex).style,
        beatLayout: card.videoLayout ?? rotationFor(spec.date, cardIndex).beatLayout,
        // Key points fill the lower card: the card's own, else its video captions.
        points: card.points?.length ? card.points : pointsFromScenes(card.scenes, card.headline ?? '', card.statValue ?? ''),
      };

      report.look = `card ${options.style}, slides ${options.beatLayout}`;
      log(`${card.slug}: look: ${report.look}`);

      // Always a 9:16 card too: the Stories job (scripts/publish_stories.py) posts it full-screen.
      const formats = Array.from(new Set<CardFormat>([...(card.formats ?? ['portrait']), 'story']));
      for (const format of formats) {
        try {
          const canvas = document.createElement('canvas');
          drawCard(canvas, { ...options, format });
          const blob = await canvasToBlob(canvas);
          if (!blob) {
            throw new Error('empty blob');
          }
          await upload(`${card.slug}_${formatSizes[format].suffix}.png`, blob);
          rendered += 1;
          report.files.push(`${card.slug}_${formatSizes[format].suffix}.png`);
          log(`✓ ${card.slug}_${formatSizes[format].suffix}.png`, 'ok');
        } catch (error) {
          failed += 1;
          report.errors.push(`${format}: ${String(error)}`);
          log(`✗ ${card.slug} ${format}: ${String(error)}`, 'err');
        }
      }

      if (card.video && videoExportSupported()) {
        // Per-beat media from its photoQuery: REAL news footage when a free-to-reuse clip names the
        // subject and is recent (Wikimedia Commons — see newsClips.ts; strict match), otherwise a
        // licensed photo (falls back to the main photo). `clips: false` on a card turns clips off.
        let beatPhotos: BeatMedia[] = [];
        const usedClips = new Set<string>();
        log(`${card.slug}: picking beat media for ${card.photoQueries?.length ?? 0} beat(s)…`);
        // Real footage first: the owner's own clips (one at a time, so two slides never get the same one).
        const ownMedia: (BeatClip | null)[] = [];
        const usedOwn = new Set<string>();
        const slideCount = Math.min(6, Math.max(card.photoQueries?.length ?? 0, (card.scenes ?? []).filter((scene) => scene.trim()).length));
        for (let index = 0; index < slideCount; index += 1) {
          const line = [card.scenes?.[index], card.narration?.[index]].filter(Boolean).join(' — ');
          const own = await withTimeout(ownClip(card.photoQueries?.[index] ?? '', line, usedOwn), 160_000).catch(() => null);
          ownMedia[index] = own;
          if (own) log(`${card.slug}: beat ${index + 1} uses your own footage (${own.label})`, 'ok');
        }
        if (card.photoQueries?.length || ownMedia.some(Boolean)) {
          beatPhotos = await Promise.all(
            Array.from({ length: Math.max(card.photoQueries?.length ?? 0, ownMedia.length) }, (_, index) => card.photoQueries?.[index] ?? null).map(async (query, index): Promise<BeatMedia> => {
              if (ownMedia[index]) return ownMedia[index];
              if (!query) return null;
              if (card.clips !== false) {
                // Bounded: a stuck lookup falls back to a photo instead of freezing every card after it.
                const clip = await withTimeout(findBestClip(query, { strict: true, used: usedClips }), 45_000).catch(() => null);
                if (clip) {
                  log(`${card.slug}: beat clip "${query}" — ${clip.title} (${clip.label})`, 'ok');
                  return { video: clip.video, label: clip.label, start: clip.start, credit: clip.credit };
                }
              }
              const best = await withTimeout(findBestPhoto(query), 45_000).catch(() => null);
              if (best) log(`${card.slug}: beat photo "${query}" — ${best.credit}`, 'ok');
              return best?.image ?? null;
            }),
          );
          // No picture twice in one video (the 2 Dec rate-cut video showed "Bank of Ghana" and "cedi"
          // photos twice each): a beat whose photo is already on screen elsewhere — the card's own
          // photo included — looks again for a different one of the same subject.
          const seen = new Set<string>(photo ? [photoKey(photo.src)] : []);
          for (let index = 0; index < beatPhotos.length; index += 1) {
            const media = beatPhotos[index];
            const query = card.photoQueries?.[index] ?? '';
            if (isBeatClip(media)) {
              report.beats.push({ query, kind: 'clip', credit: media.credit ?? media.label }); // "by · licence · page": credited in the post text when the licence asks
              continue;
            }
            if (!media) {
              report.beats.push({ query, kind: 'none' });
              continue;
            }
            const image = media;
            if (seen.has(photoKey(image.src))) {
              // Never the same picture twice, and no second-best search for "another" photo: that is
              // how an unrelated World Bank photo reached a Dec 2026 budget video. A text slide instead.
              beatPhotos[index] = null;
              report.beats.push({ query, kind: 'none', repeat: true });
              log(`${card.slug}: beat ${index + 1} photo was a repeat — text slide`, 'ok');
              continue;
            }
            seen.add(photoKey(image.src));
            report.beats.push({ query, kind: 'photo', url: image.src });
          }
        }
        // Moving pictures beat stills: a slide left without a fitting photo gets stock footage of what its
        // line describes (brollQueries, e.g. "fire engine spraying water"), labelled as illustrative so
        // nobody takes it for the event itself. The PC helper fetches it (the Pexels key stays local).
        const sceneCount = (card.scenes ?? []).filter((scene) => scene.trim()).length;
        const usedStock = new Set<string>();
        for (let index = 0; index < Math.min(sceneCount, 6); index += 1) {
          const query = (card.brollQueries?.[index] ?? '').trim();
          if (beatPhotos[index] || !query) continue;
          const line = [card.scenes?.[index], card.narration?.[index]].filter(Boolean).join(' — ');
          const clip = await withTimeout(stockClip(query, line, usedStock), 90_000).catch(() => null);
          if (!clip) {
            log(`${card.slug}: no stock footage for "${query}" — text slide`);
            continue;
          }
          beatPhotos[index] = clip;
          const entry = report.beats.find((beat, i) => i === index);
          if (entry) Object.assign(entry, { kind: 'broll', credit: clip.label, query });
          else report.beats[index] = { query, kind: 'broll', credit: clip.label };
          log(`${card.slug}: b-roll "${query}" (${clip.label})`, 'ok');
        }
        const hasClips = beatPhotos.some(isBeatClip);
        log(`${card.slug}: beat media ready (${beatPhotos.filter(isBeatClip).length} clip(s), ${beatPhotos.filter((m) => m && !isBeatClip(m)).length} photo(s)) — exporting video…`);
        const videoStarted = performance.now();
        let nextMark = 0.1;
        const progress = (p: number) => {
          if (p >= nextMark) {
            log(`${card.slug}: video ${Math.round(p * 100)}% (${Math.round((performance.now() - videoStarted) / 1000)}s)`);
            nextMark = Math.floor(p * 10) / 10 + 0.1;
          }
        };
        // Music: the card's own track, else a real track that fits its mood, else voice only. Never the
        // generated tone (viewers heard it as a hum under every video, Dec 2026).
        const moodTrack = card.music ? null : trackForMood(card.sound, await serverTracks(), card.slug);
        const musicUrl = card.music ? (/^https?:/.test(card.music) ? card.music : `${SERVER}/music/${card.music.split('/').pop()}`) : moodTrack?.url;
        log(`${card.slug}: music ${musicUrl ? `"${card.music ?? moodTrack?.label}"` : 'none (voice only)'}`);
        // The licence of a CC BY track asks for a credit: news_run puts it in the post text.
        const usedTrack = moodTrack ?? (card.music ? (await serverTracks()).find((t) => t.url.endsWith(`/${card.music?.split('/').pop()}`)) : undefined);
        if (musicUrl) report.music = { file: musicUrl.split('/').pop() ?? '', credit: usedTrack?.credit ?? '' };
        try {
          const { blob, extension } = await withTimeout(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, motion: card.motion, sound: 'none', musicUrl, voice: card.voice, voiceName: card.voiceName, hook: card.hook, question: card.question, requireVoice: true }, progress), hasClips ? 300_000 : 240_000); // a narrated ~50s video takes >90s to encode; clips also seek
          log(`${card.slug}: video encoded in ${Math.round((performance.now() - videoStarted) / 1000)}s`);
          await upload(`${card.slug}_9x16.${extension}`, blob);
          rendered += 1;
          report.files.push(`${card.slug}_9x16.${extension}`);
          log(`✓ ${card.slug}_9x16.${extension} (${Math.round(blob.size / 1024)} KB)`, 'ok');
        } catch (error) {
          // No voice (allowance used up, voice service down): rather than a silent photo post, make the
          // music edition - the same slides with the whole story as read-along captions over the music
          // (owner, Dec 24: "some images can also have sound to attract viewership"). Without a music
          // track the post still falls back to its card image: never a silent video.
          let saved = false;
          // First the PC's own offline voice (Kokoro "Heart", owner's pick, Dec 24): no allowance and no
          // internet, so a used-up Groq allowance still gives a voiced video. The helper picks the voice.
          if (/no voiceover/.test(String(error)) && card.voice && card.voice !== 'none' && card.voice !== 'kokoro') {
            log(`${card.slug}: ${card.voice} voice failed (${String(error).slice(0, 90)}) - backup voice (Kokoro)`);
            try {
              const { blob, extension } = await withTimeout(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, motion: card.motion, sound: 'none', musicUrl, voice: 'kokoro', hook: card.hook, question: card.question, requireVoice: true }, progress), hasClips ? 420_000 : 360_000);
              await upload(`${card.slug}_9x16.${extension}`, blob);
              rendered += 1;
              report.files.push(`${card.slug}_9x16.${extension}`);
              report.backupVoice = 'kokoro';
              report.voiceError = String(error).slice(0, 200);
              saved = true;
              log(`✓ ${card.slug}_9x16.${extension} backup voice (${Math.round(blob.size / 1024)} KB)`, 'ok');
            } catch (again) {
              report.errors.push(`backup voice: ${String(again).slice(0, 200)}`);
            }
          }
          if (!saved && /no voiceover/.test(String(error)) && musicUrl) {
            log(`${card.slug}: no voice (${String(error).slice(0, 90)}) - making the music edition`);
            try {
              const { blob, extension } = await withTimeout(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, motion: card.motion, sound: 'none', musicUrl, voice: 'none', hook: card.hook, question: card.question, readAlong: true }, progress), hasClips ? 300_000 : 240_000);
              await upload(`${card.slug}_9x16.${extension}`, blob);
              rendered += 1;
              report.files.push(`${card.slug}_9x16.${extension}`);
              report.edition = 'music';
              report.voiceError = String(error).slice(0, 200);
              saved = true;
              log(`✓ ${card.slug}_9x16.${extension} music edition (${Math.round(blob.size / 1024)} KB)`, 'ok');
            } catch (again) {
              report.errors.push(`music edition: ${String(again)}`);
            }
          }
          if (!saved) {
            failed += 1;
            report.errors.push(`video: ${String(error)}`);
            log(`✗ ${card.slug} video: ${String(error)}`, 'err');
          }
        }
      }

      try {
        await upload(`${card.slug}.render.json`, new Blob([JSON.stringify(report, null, 1)], { type: 'application/json' }));
      } catch {
        // The supervisor still inspects the image itself when the report is missing.
      }
    }
  } catch (error) {
    log(`FATAL: ${String(error)}`, 'err');
    failed += 1;
  }

  log(`Done: ${rendered} files, ${failed} failures`);
  try {
    await fetch(`${SERVER}/done?rendered=${rendered}&failed=${failed}`);
  } catch {
    // Server already gone — nothing to report to.
  }
  document.title = 'RENDER-DONE';
}

void run();
