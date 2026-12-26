// Headless batch renderer: fetches a card spec from the local render server,
// draws every card in every requested size, records the videos, and POSTs the
// files back to the server. Driven by scripts/render_assets.py.
import type { BeatLayout, CaptionLook, CardFormat, CardOptions, CardStyle, CardTemplate, ChipLabel } from './cardEngine';
import { drawCard, formatSizes, pointsFromScenes, rotationFor } from './cardEngine';
import { fetchArticleImage } from './article';
import { extractEntities, findBestPhoto, isDrawing, loadImage, loadImageWithProxyFallback, neutralJusticeQuery, photoKey, plainSubject, type PhotoPick } from './imageSearch';
import { exportCardVideo, videoExportSupported } from './videoExport';
import type { VideoSound } from './videoExport';
import { findBestClip, loadClipVideo } from './newsClips';
import { isBeatClip } from './videoScenes';
import { trackForMood } from './music';
import type { MusicTrack } from './music';
import { rememberFaces } from './faceCrop';
import { isNightPicture } from './photoLook';
import { planBeats, type BeatClip, type BeatMedia } from './videoScenes';

// render_assets.py gives its port in the page's address: another program may hold the usual one for a moment.
const SERVER = `http://localhost:${new URLSearchParams(window.location.search).get('receiver') ?? '5198'}`;

// Stock b-roll for a video slide, via the PC voice helper (it downloads from Pexels once and serves the
// file with CORS + byte ranges, so the canvas stays clean and the clip can seek).
const HELPER = 'http://127.0.0.1:5199';

// The alternatives in one slide subject, in order: "fire engine spraying water | firefighters hose".
function alternatives(query?: string | null): string[] {
  const seen = new Set<string>();
  return (query ?? '').split('|').map((part) => part.trim()).filter((part) => {
    const key = part.toLowerCase();
    if (!part || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function helperQuery(query: string, line: string, used: Set<string>, story: string) {
  return `q=${encodeURIComponent(query)}&line=${encodeURIComponent(line.slice(0, 400))}` +
    `&story=${encodeURIComponent(story.slice(0, 200))}&exclude=${encodeURIComponent([...used].join(','))}`;
}

// `used`: the stock clips this video already shows or the supervisor rejected; the pick is added. The
// helper has a model look at the clip before it is used (no wrong country, no stand-ins for real people).
async function stockClip(query: string, line: string, used: Set<string>, story = ''): Promise<{ clip: BeatClip; id: string } | null> {
  const response = await fetch(`${HELPER}/stockclip?${helperQuery(query, line, used, story)}`, { signal: AbortSignal.timeout(200_000) }).catch(() => null);
  if (!response?.ok) return null;
  const { url, label, id } = (await response.json()) as { url?: string; label?: string; id?: string };
  if (!url) return null;
  const video = await loadClipVideo(url).catch(() => null);
  if (!video) return null;
  if (id) used.add(String(id));
  return { clip: { video, label: label || 'Pexels stock', start: 0 }, id: String(id ?? '') };
}

// A generic stock photo of what a slide's line shows, for a slide no footage or licensed photo fits
// (looked at by a model first, like the clips). Pexels needs no credit.
async function stockPhoto(query: string, line: string, used: Set<string>, story = ''): Promise<{ image: HTMLImageElement; id: string; url: string } | null> {
  const response = await fetch(`${HELPER}/stockphoto?${helperQuery(query, line, used, story)}`, { signal: AbortSignal.timeout(200_000) }).catch(() => null);
  if (!response?.ok) return null;
  const { url, id } = (await response.json()) as { url?: string; id?: string };
  if (!url) return null;
  const image = await loadImage(url, true, 30_000).catch(() => null);
  if (!image) return null;
  if (id) used.add(String(id));
  return { image, id: String(id ?? ''), url };
}

// Fresh picture subjects for a slide nothing else filled: named ones (licensed photo search) and generic
// ones (stock). The helper asks a model, told the story's own names so it never guesses a person's name.
type SlideSubject = { kind: 'photo' | 'broll'; subject: string };
async function slideSubjects(story: string, line: string, avoid: string[], names: string[]): Promise<SlideSubject[]> {
  const request = `${HELPER}/slidesubjects?story=${encodeURIComponent(story.slice(0, 200))}&line=${encodeURIComponent(line.slice(0, 400))}` +
    `&avoid=${encodeURIComponent(avoid.join('|'))}&names=${encodeURIComponent(names.join('|'))}`;
  const response = await fetch(request, { signal: AbortSignal.timeout(90_000) }).catch(() => null);
  if (!response?.ok) return [];
  const data = (await response.json().catch(() => ({}))) as { best?: SlideSubject[] };
  return (data.best ?? []).filter((item) => item && item.subject && (item.kind === 'photo' || item.kind === 'broll'));
}

// A model looks at a named subject's photo (or a clip's poster frame) before it goes on a slide: the right
// subject can still be the wrong picture for the line. No answer from the helper = not refused.
// `main`: the card's one main photo, with what the library calls it. `outletWaits`: the outlet's own photo is there
// too, so only a clear yes counts: a skyline, an office building or a logo standing in for the story is turned down.
async function looksRight(url: string, query: string, line: string, story: string, main?: { title: string; outletWaits: boolean }): Promise<boolean> {
  const strict = main?.outletWaits === true;
  const request = `${HELPER}/looknamed?url=${encodeURIComponent(url)}&q=${encodeURIComponent(query)}` +
    `&line=${encodeURIComponent(line.slice(0, 400))}&story=${encodeURIComponent(story.slice(0, 200))}` +
    (main ? `&title=${encodeURIComponent(main.title || query)}${strict ? '&strict=1' : ''}` : '');
  const response = await fetch(request, { signal: AbortSignal.timeout(90_000) }).catch(() => null);
  if (!response?.ok) return !strict;
  const data = (await response.json().catch(() => ({}))) as { ok?: boolean };
  return strict ? data.ok === true : data.ok !== false;
}

// The best main photo of several second-best ones, judged side by side (resolver.best_photo): its place in the list,
// -1 = none of them, null = no answer.
async function bestOf(pictures: { url: string; title: string; query: string; note?: string }[], story: string, line: string): Promise<number | null> {
  const response = await fetch(`${HELPER}/bestphoto`, {
    method: 'POST',
    body: JSON.stringify({ story, line, pictures: pictures.map(({ url, title, query, note }) => ({ url, title, query, note })) }),
    signal: AbortSignal.timeout(200_000),
  }).catch(() => null);
  if (!response?.ok) return null;
  const { best } = (await response.json().catch(() => ({}))) as { best?: number | null };
  return typeof best === 'number' && best < pictures.length ? best : null;
}

// Where the faces are in a photo, so the card and the slides don't cut through one (faceCrop.ts). Without an answer
// the usual cut stays.
async function noteFaces(photo: HTMLImageElement): Promise<number | null> {
  try {
    const scale = Math.min(1, 640 / Math.max(photo.naturalWidth, photo.naturalHeight));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(photo.naturalWidth * scale);
    canvas.height = Math.round(photo.naturalHeight * scale);
    canvas.getContext('2d')?.drawImage(photo, 0, 0, canvas.width, canvas.height);
    const picture = await new Promise<Blob | null>((done) => canvas.toBlob(done, 'image/jpeg', 0.85));
    if (!picture) return null;
    const response = await fetch(`${HELPER}/faces`, { method: 'POST', body: picture, signal: AbortSignal.timeout(20_000) });
    if (!response.ok) return null;
    const faces = ((await response.json()) as { faces?: number[][] }).faces ?? [];
    rememberFaces(photo, faces);
    return faces.length;
  } catch {
    return null; // The usual cut.
  }
}

// A city at night makes a dark card (owner, Dec 24: "it makes the cards a little dark"). A picture with a face in it
// never counts as one: darkness says nothing about a portrait, least of all a dark-skinned person's.
async function tooDark(photo: HTMLImageElement): Promise<boolean> {
  return isNightPicture(photo) && (await noteFaces(photo)) === 0;
}

// The owner's own footage (footage/ on the PC, named for what it shows): real video of the story,
// used ahead of every other picture when its name matches the slide. Same helper, same clip format.
async function ownClip(query: string, line: string, used: Set<string>): Promise<{ clip: BeatClip; id: string } | null> {
  const request = `${HELPER}/ownclip?q=${encodeURIComponent(query)}&line=${encodeURIComponent(line.slice(0, 400))}` +
    `&exclude=${encodeURIComponent([...used].join(','))}`;
  const response = await fetch(request, { signal: AbortSignal.timeout(150_000) }).catch(() => null);
  if (!response?.ok) return null;
  const { url, label, id } = (await response.json()) as { url?: string; label?: string; id?: string };
  if (!url) return null;
  const video = await loadClipVideo(url).catch(() => null);
  if (!video) return null;
  if (id) used.add(String(id));
  return { clip: { video, label: label || 'GreaterNews footage', start: 0, credit: label || 'GreaterNews footage' }, id: String(id ?? '') };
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

// A second player for the same clip: the opener and the slide show different moments of it at once.
async function copyClip(clip: BeatClip): Promise<BeatClip | null> {
  const video = document.createElement('video');
  video.muted = true;
  video.playsInline = true;
  video.preload = 'auto';
  if (clip.video.crossOrigin !== null) video.crossOrigin = clip.video.crossOrigin;
  const ready = new Promise<boolean>((resolve) => {
    window.setTimeout(() => resolve(false), 15000);
    video.onloadeddata = () => resolve(true);
    video.onerror = () => resolve(false);
  });
  video.src = clip.video.currentSrc || clip.video.src;
  return (await ready) ? { ...clip, video } : null;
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
  captionLook?: CaptionLook;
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
  // Real footage of the story from newsrooms that license it for reuse (Creative Commons, e.g. 3News on
  // YouTube), found, checked and cut per slide on the PC by scripts/news_footage.py before the render.
  newsFootage?: Array<{ file: string; beat: number; credit?: string; shows?: string; source?: string }>;
  // Written by the supervisor (scripts/supervisor.py): pictures its editor rejected for this video
  // ("photo:<url key>", "px:<Pexels clip id>", "pxp:<Pexels photo id>", "clip:<Commons title>",
  // "news:<file>", "own:<id>"), never used again; and slides that must stay text (its last resort).
  rejectedPictures?: string[];
  textSlides?: number[];
  photoStock?: string; // the stock subject of the main photo this card already showed (pinned by the supervisor)
  motion?: 'subtle' | 'dynamic' | 'minimal';
  sound?: VideoSound;
  music?: string; // a track in public/music/ (file name) or a full URL — overrides the synth bed
  voice?: 'none' | 'google' | 'elevenlabs' | 'groq' | 'kokoro';
  voiceName?: string;
};

type RenderSpec = {
  date: string;
  cards: CardSpec[];
  recentPhotos?: string[]; // the main photos of the last two weeks' other cards (render_assets.py)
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

// A PC that is out of memory for a moment refuses the file; a finished video was thrown away for it (Dec 26).
async function upload(name: string, blob: Blob) {
  for (let wait = 3; ; wait *= 2) {
    try {
      const response = await fetch(`${SERVER}/save?name=${encodeURIComponent(name)}`, { method: 'POST', body: blob });
      if (response.ok) return;
      throw new Error(`Upload failed: HTTP ${response.status}`);
    } catch (error) {
      if (wait > 24) throw error;
      log(`${name}: not saved (${String(error).slice(0, 80)}), trying again in ${wait}s`);
      await new Promise((resolve) => window.setTimeout(resolve, wait * 1000));
    }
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
type PhotoSource = 'photoUrl' | 'justice' | 'article' | 'search' | 'fallback' | 'stock' | 'none';
type RenderReport = {
  slug: string;
  photo: { source: PhotoSource; query?: string; credit: string; url?: string; id?: string };
  // kind 'main': the card's main photo; 'reuse': the story's pictures again with an effect (videoScenes.planBeats).
  beats: Array<{ query: string; kind: 'clip' | 'news' | 'photo' | 'broll' | 'main' | 'reuse' | 'none'; credit?: string; url?: string; key?: string; effect?: string }>;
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

// For the video itself: gives up when it stops moving, not when it is only slow. A fixed five minutes threw a
// good video away on Dec 26, when another program kept the PC busy (they normally take one to two and a half).
function whileMoving<T>(promise: Promise<T>, lastMove: () => number, stuckMs = 300_000, mostMs = 900_000): Promise<T> {
  const began = performance.now();
  return new Promise<T>((resolve, reject) => {
    const watch = window.setInterval(() => {
      const now = performance.now();
      const why = now - Math.max(began, lastMove()) > stuckMs ? `stood still for ${Math.round(stuckMs / 1000)}s`
        : now - began > mostMs ? `timed out after ${Math.round(mostMs / 1000)}s` : '';
      if (why) {
        window.clearInterval(watch);
        reject(new Error(why));
      }
    }, 2000);
    promise.then(resolve, reject).finally(() => window.clearInterval(watch));
  });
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

    // Our search finds the same portrait of a person every time, so a photo another card showed in the last two
    // weeks only comes back when there is nothing else (a London court stood on 16 cards in Dec 2026).
    const recent = new Set((spec.recentPhotos ?? []).map(photoKey));

    for (const [cardIndex, card] of spec.cards.entries()) {
      // Photos the supervisor's editor rejected for this card never come back.
      const never = (card.rejectedPictures ?? []).filter((key) => key.startsWith('photo:')).map((key) => key.slice(6));
      const search = (query: string, exclude: Iterable<string>, licensedOnly = false) =>
        withTimeout(findBestPhoto(query, { exclude: new Set(exclude), licensedOnly }), 45_000).catch(() => null);
      const findFresh = async (query: string) => {
        const subjects = new Set([query, plainSubject(query) || query]);
        for (const exclude of recent.size ? [[...recent, ...never], never] : [never]) {
          for (const subject of subjects) {
            const found = await search(subject, exclude);
            if (found) return found;
          }
        }
        return null;
      };
      let photo: HTMLImageElement | null = null;
      let photoCredit = '';
      const report: RenderReport = { slug: card.slug, photo: { source: 'none', credit: '' }, beats: [], files: [], errors: [] };

      type Found = { pick: PhotoPick; source: 'justice' | 'search' | 'fallback' | 'stock'; query: string; id?: string; note?: string };
      const suits = ({ pick, query }: Found, outletWaits = false) =>
        looksRight(pick.url, query, card.subline || card.attribution || '', card.headline ?? '', { title: pick.title, outletWaits });
      const usePhoto = ({ pick, source, query, id }: Found) => {
        photo = pick.image;
        photoCredit = pick.credit;
        report.photo = { source, query, credit: pick.fullCredit, url: pick.url, ...(id ? { id } : {}) };
      };
      // What to tell the model about a picture that isn't a clear photo ('' for one that is).
      const weakness = async (pick: PhotoPick) =>
        (isDrawing(pick) ? 'a logo, flag or map' : (await tooDark(pick.image)) ? 'a dark night picture' : '');
      // A photo of the card's own subject goes on the card when it suits the story. A logo, flag or map of it, a night
      // picture and the story's other subjects are second best: they are kept, and the best of them is chosen side by
      // side. One that was turned down is the very last resort (a church in Queens, New York, for the Black Queens).
      const pool: Found[] = [];
      let refused: Found | null = null;
      const consider = async (found: Found) => {
        never.push(photoKey(found.pick.url));   // asked about once: the next search finds another one
        if (!isDrawing(found.pick) && !(await suits(found))) {
          refused ??= found;
          log(`${card.slug}: the photo for "${found.query}" doesn't suit the story — looking for another`);
          return;
        }
        const note = await weakness(found.pick);
        if (note) {
          pool.push({ ...found, note });
          log(`${card.slug}: only ${note} for "${found.query}" — looking for something better`);
          return;
        }
        usePhoto(found);
        log(`${card.slug}: photo via "${found.query}" — ${found.pick.credit}`, 'ok');
      };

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
        const best = await findFresh(justiceQuery);
        const found: Found | null = best && { pick: best, source: 'justice', query: justiceQuery };
        if (found && !isDrawing(found.pick) && (await suits(found))) {   // a London court is no picture of a road crash
          usePhoto(found);
          log(`${card.slug}: sensitive story — neutral justice image (${found.pick.credit})`, 'ok');
        }
      }

      // Our own licensed photo when it really shows the story; the outlet's photo helps out when we have none
      // (owner, Dec 26). Of 22 Ghana stories ours was as good for 6: for the others it was a building or a logo.
      let standIn: PhotoPick | null = null;
      if (!photo && card.articleUrl && card.photoQuery) {
        const best = await search(card.photoQuery, [...recent, ...never], true);
        const ours: Found | null = best && { pick: best, source: 'search', query: card.photoQuery };
        if (ours && !isDrawing(ours.pick) && (await suits(ours, true)) && !(await tooDark(ours.pick.image))) {
          usePhoto(ours);
          log(`${card.slug}: our own photo "${card.photoQuery}" shows the story — ${ours.pick.credit}`, 'ok');
        } else if (ours) {
          standIn = ours.pick;
          log(`${card.slug}: our photo for "${card.photoQuery}" only stands in for the story — trying the outlet's`);
        }
      }

      // Source-article image (outlet's own photo, credited to the outlet on the card and in the post's sources).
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
        const best = standIn ?? (await findFresh(card.photoQuery));
        if (best) await consider({ pick: best, source: 'search', query: card.photoQuery });
        else log(`${card.slug}: no licensed photo found for "${card.photoQuery}" — trying other subjects`, 'err');
        const second = best && !photo ? await findFresh(card.photoQuery) : null;   // another one of the same person or place
        if (second) await consider({ pick: second, source: 'search', query: card.photoQuery });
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
          if (pool.length >= 4) break;
          const best = await findFresh(query);
          if (!best) continue;
          never.push(photoKey(best.url));
          pool.push({ pick: best, source: 'fallback', query, note: await weakness(best) });
        }
        // A generic stock photo of what the story is about, looked at by a model first (owner, Dec 24: "every card
        // should at least have a good corresponding image"): one more to choose from, and the last try when there is
        // nothing else. A stock photo the editor rejected comes back as "pxp:<id>".
        const rejectedStock = new Set((card.rejectedPictures ?? []).filter((key) => key.startsWith('pxp:')).map((key) => key.slice(4)));
        const story = card.headline ?? '';
        const line = [card.headline, card.subline].filter(Boolean).join(' — ');
        // The stock subject this card already showed (pinned by the supervisor, so a re-render keeps the
        // same photo: Dec 25 a re-pinned b-roll subject lost a card its photo and the story was held),
        // then the writer's b-roll subjects for every slide (calm ones for a tragedy), then fresh ones.
        const generic: string[] = [];
        const addSubject = (subject: string) => {
          const key = subject.trim().toLowerCase();
          if (key && !generic.some((known) => known.toLowerCase() === key)) generic.push(subject.trim());
        };
        if (card.photoStock) addSubject(card.photoStock);
        (card.brollQueries ?? []).forEach((query) => alternatives(query).forEach(addSubject));
        const findStock = async (subjects: string[]): Promise<Found | null> => {
          for (const query of subjects) {
            const found = await withTimeout(stockPhoto(query, line, rejectedStock, story), 210_000).catch(() => null);
            if (found) {
              return { pick: { image: found.image, title: `stock photo: ${query}`, credit: '', fullCredit: '', url: found.url, graphic: false }, source: 'stock', query, id: found.id };
            }
          }
          return null;
        };
        if (pool.length) {
          const stock = await findStock(generic.slice(0, 2));
          if (stock) pool.push(stock);
          const best = await bestOf(pool.map(({ pick, query, note }) => ({ url: pick.url, title: pick.title, query, note })), story, card.subline || card.attribution || '');
          // Without an answer: the first real photo by day. The others wait for the stock tries below.
          const chosen = best === null ? pool.find((found) => !found.note) : pool[best];
          if (chosen) {
            usePhoto(chosen);
            log(`${card.slug}: photo via ${chosen.source} "${chosen.query}"${chosen.note ? `, ${chosen.note}` : ''}, ${best === null ? 'the first' : 'the best'} of ${pool.length} — ${chosen.pick.credit || 'stock'}`, 'ok');
          } else {
            log(`${card.slug}: none of ${pool.length} picture(s) tells the story — trying stock photos`);
          }
        }
        if (!photo) {
          let stock = await findStock(generic.slice(0, 4));
          if (!stock) {   // fresh subjects always get the last tries (a no-match is cached, so this stays quick)
            const names = [card.photoQuery, ...(card.photoFallbacks ?? [])].filter((name): name is string => !!name && !!name.trim());
            const fresh = (await slideSubjects(story, line, [...tried, ...generic], names))
              .filter((item) => item.kind === 'broll' && !generic.some((known) => known.toLowerCase() === item.subject.toLowerCase()))
              .map((item) => item.subject);
            stock = await findStock(fresh.slice(0, 2));
          }
          if (stock) {
            usePhoto(stock);
            log(`${card.slug}: photo via stock "${stock.query}" (looked at first)`, 'ok');
          }
        }
        const last = pool.find((found) => found.source !== 'stock') ?? refused;   // the supervisor's editor still looks at it
        if (!photo && last) {
          usePhoto(last);
          log(`${card.slug}: nothing better than ${last.note || 'the photo that was turned down'} for "${last.query}"`);
        }
        if (!photo) {
          log(`${card.slug}: NO PHOTO — placeholder used (the supervisor will hold or repair this card)`, 'err');
        }
      }
      if (report.photo.url) recent.add(photoKey(report.photo.url));   // the next card gets another one
      if (photo) await noteFaces(photo);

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
        captionLook: card.captionLook ?? rotationFor(spec.date, cardIndex).captionLook,
        // Key points fill the lower card: the card's own, else its video captions.
        points: card.points?.length ? card.points : pointsFromScenes(card.scenes, card.headline ?? '', card.statValue ?? ''),
      };

      report.look = `card ${options.style}, slides ${options.beatLayout}, captions ${options.captionLook}`;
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
        // Every slide gets a picture that fits it (owner, Dec 24: "every card should at least have a good
        // corresponding image or footage"). In order: the owner's own footage; licensed newsroom footage of the
        // story; a Commons clip or licensed photo of the slide's named subject; stock footage of what its line
        // shows; a stock photo of it (stock picks are looked at by a model first); then fresh subjects from a
        // model, tried the same way. photoQueries / brollQueries may hold alternatives ("a | b"). No picture
        // shows twice, pictures the supervisor rejected are never used again, and its textSlides stay text.
        const sceneCount = (card.scenes ?? []).filter((scene) => scene.trim()).length;
        const slideCount = Math.min(6, Math.max(card.photoQueries?.length ?? 0, sceneCount));
        const beatPhotos: BeatMedia[] = Array.from({ length: slideCount }, () => null);
        report.beats = Array.from({ length: slideCount }, (_, index) => ({ query: card.photoQueries?.[index] ?? '', kind: 'none' as const }));
        const rejected = new Set(card.rejectedPictures ?? []);
        const rejectedAs = (prefix: string) => [...rejected].filter((key) => key.startsWith(prefix)).map((key) => key.slice(prefix.length));
        const textOnly = new Set(card.textSlides ?? []);
        const open = (index: number) => !beatPhotos[index] && !textOnly.has(index);
        const lineOf = (index: number) => [card.scenes?.[index], card.narration?.[index]].filter(Boolean).join(' — ');
        const story = card.headline ?? '';
        const names = [card.photoQuery, ...(card.photoFallbacks ?? [])].filter((name): name is string => !!name && !!name.trim());
        log(`${card.slug}: picking pictures for ${slideCount} slide(s)…`);

        // 1. The owner's own footage, one slide at a time (two slides never get the same clip).
        const usedOwn = new Set<string>(rejectedAs('own:'));
        for (let index = 0; index < slideCount; index += 1) {
          if (!open(index)) continue;
          const own = await withTimeout(ownClip(card.photoQueries?.[index] ?? '', lineOf(index), usedOwn), 160_000).catch(() => null);
          if (!own) continue;
          beatPhotos[index] = { ...own.clip, real: true };
          report.beats[index] = { query: report.beats[index].query, kind: 'clip', credit: own.clip.credit ?? own.clip.label, key: `own:${own.id}` };
          log(`${card.slug}: slide ${index + 1} uses your own footage (${own.clip.label})`, 'ok');
        }

        // 2. Real footage of the story from a newsroom that licenses it for reuse (newsFootage, cut on the PC).
        for (const entry of card.newsFootage ?? []) {
          const beat = Number(entry?.beat);
          if (!entry?.file || !Number.isInteger(beat) || beat < 0 || beat >= slideCount || !open(beat) || rejected.has(`news:${entry.file}`)) continue;
          const video = await loadClipVideo(`${HELPER}/stockfile/${encodeURIComponent(entry.file)}`).catch(() => null);
          if (!video) {
            log(`${card.slug}: news footage ${entry.file} would not load — skipped`);
            continue;
          }
          const credit = entry.credit || 'news footage';
          beatPhotos[beat] = { video, label: credit, start: 0, credit, source: 'news', real: true };
          report.beats[beat] = { query: entry.shows ?? '', kind: 'news', credit, key: `news:${entry.file}` };
          log(`${card.slug}: slide ${beat + 1} uses real footage (${credit.split(' · ')[0]}: ${entry.shows ?? ''})`, 'ok');
        }

        // 3. The slide's named subject: a Commons clip, else a licensed photo that isn't on screen already.
        const usedClips = new Set<string>(rejectedAs('clip:'));
        const onScreen = new Set<string>([...(photo ? [photoKey(photo.src)] : []), ...rejectedAs('photo:')]);
        // Each pick is looked at by a model first (helper); a refused one is never tried again in this video.
        const namedPicture = async (index: number, query: string) => {
          if (card.clips !== false) {
            for (let attempt = 0; attempt < 2; attempt += 1) {
              const clip = await withTimeout(findBestClip(query, { strict: true, used: usedClips }), 45_000).catch(() => null);
              if (!clip) break;
              if (clip.poster && !(await looksRight(clip.poster, query, lineOf(index), story))) {
                log(`${card.slug}: slide ${index + 1} clip "${clip.title}" doesn't suit the line — looking again`);
                continue;   // findBestClip put its title in usedClips: the next try skips it
              }
              beatPhotos[index] = { video: clip.video, label: clip.label, start: clip.start, credit: clip.credit, real: true };
              report.beats[index] = { query, kind: 'clip', credit: clip.credit, key: `clip:${clip.title}` };
              log(`${card.slug}: slide ${index + 1} clip "${query}" — ${clip.title} (${clip.label})`, 'ok');
              return true;
            }
          }
          for (let attempt = 0; attempt < 2; attempt += 1) {
            const best = await withTimeout(findBestPhoto(query, { exclude: onScreen }), 45_000).catch(() => null);
            if (!best) return false;
            onScreen.add(photoKey(best.url));
            if (!(await looksRight(best.url, query, lineOf(index), story))) {
              log(`${card.slug}: slide ${index + 1} photo for "${query}" doesn't suit the line — looking again`);
              continue;
            }
            beatPhotos[index] = best.image;
            report.beats[index] = { query, kind: 'photo', url: best.url, credit: best.fullCredit, key: `photo:${photoKey(best.url)}` };
            log(`${card.slug}: slide ${index + 1} photo "${query}" — ${best.credit}`, 'ok');
            return true;
          }
          return false;
        };
        for (let index = 0; index < slideCount; index += 1) {
          for (const query of alternatives(card.photoQueries?.[index])) {
            if (!open(index) || (await namedPicture(index, query))) break;
          }
        }

        // 4. Stock footage of what the line shows, else 5. a stock photo of it.
        const usedStock = new Set<string>(rejectedAs('px:'));
        const usedStockPhotos = new Set<string>(rejectedAs('pxp:'));
        if (report.photo.source === 'stock' && report.photo.id) usedStockPhotos.add(report.photo.id); // the opening card shows it
        const stockPicture = async (index: number, subjects: string[]) => {
          for (const query of subjects) {
            const found = await withTimeout(stockClip(query, lineOf(index), usedStock, story), 210_000).catch(() => null);
            if (found) {
              beatPhotos[index] = found.clip;
              report.beats[index] = { query, kind: 'broll', credit: found.clip.label, key: `px:${found.id}` };
              log(`${card.slug}: slide ${index + 1} b-roll "${query}"`, 'ok');
              return true;
            }
          }
          for (const query of subjects) {
            const found = await withTimeout(stockPhoto(query, lineOf(index), usedStockPhotos, story), 210_000).catch(() => null);
            if (found) {
              beatPhotos[index] = found.image;
              report.beats[index] = { query, kind: 'photo', url: found.url, credit: 'Pexels', key: `pxp:${found.id}` };
              log(`${card.slug}: slide ${index + 1} stock photo "${query}"`, 'ok');
              return true;
            }
          }
          return false;
        };
        for (let index = 0; index < slideCount; index += 1) {
          if (open(index)) await stockPicture(index, alternatives(card.brollQueries?.[index]));
        }

        // 6. Still nothing: fresh subjects from a model (named ones as licensed photos, generic ones as stock).
        for (let index = 0; index < slideCount; index += 1) {
          if (!open(index)) continue;
          // Told what the other slides already show, so five slides don't all get a gavel.
          const elsewhere = report.beats.filter((beat, other) => other !== index && beat.kind !== 'none' && beat.query).map((beat) => beat.query);
          const tried = [...alternatives(card.photoQueries?.[index]), ...alternatives(card.brollQueries?.[index]), ...elsewhere];
          const fresh = await withTimeout(slideSubjects(story, lineOf(index), tried, names), 95_000).catch(() => [] as SlideSubject[]);
          log(`${card.slug}: slide ${index + 1} had no picture — trying ${fresh.map((item) => item.subject).join(' / ') || 'nothing new'}`);
          for (const item of fresh) {
            if (!open(index)) break;
            if (item.kind === 'photo') await namedPicture(index, item.subject);
            else await stockPicture(index, [item.subject]);
          }
          if (open(index)) log(`${card.slug}: slide ${index + 1} found no fitting picture — text slide`, 'err');
        }
        // Slides nothing new fitted show the main photo once, then the story's pictures again with an
        // effect (the same plan the video uses), so the supervisor knows they are reused by design.
        planBeats(beatPhotos, Math.min(6, sceneCount), photo).forEach((plan, index) => {
          if (plan.kind === 'main') report.beats[index] = { query: '', kind: 'main' };
          else if (plan.kind === 'reuse') report.beats[index] = { query: '', kind: 'reuse', effect: plan.reuse.reuse };
        });
        await Promise.all(beatPhotos.map((media) => (media && !isBeatClip(media) ? noteFaces(media as HTMLImageElement) : null)));
        const reused = report.beats.filter((entry) => entry.kind === 'reuse').length;
        if (reused) log(`${card.slug}: ${reused} slide(s) show the story's pictures again with an effect (split, zoom or pan)`, 'ok');
        // Real footage of the story plays in the opening card too (its second half), not only on its slide.
        const footage = beatPhotos.find((media): media is BeatClip => isBeatClip(media) && media.real === true);
        const openerClip = footage ? await copyClip(footage) : null;
        if (openerClip) log(`${card.slug}: the opener cuts to the story's footage`, 'ok');
        log(`${card.slug}: beat media ready (${beatPhotos.filter(isBeatClip).length} clip(s), ${beatPhotos.filter((m) => m && !isBeatClip(m)).length} photo(s)) — exporting video…`);
        const videoStarted = performance.now();
        let nextMark = 0.1;
        let moved = 0;
        const progress = (p: number) => {
          moved = performance.now();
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
          const { blob, extension } = await whileMoving(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, openerClip, motion: card.motion, sound: 'none', musicUrl, voice: card.voice, voiceName: card.voiceName, hook: card.hook, question: card.question, requireVoice: true }, progress), () => moved);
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
              const { blob, extension } = await whileMoving(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, openerClip, motion: card.motion, sound: 'none', musicUrl, voice: 'kokoro', hook: card.hook, question: card.question, requireVoice: true }, progress), () => moved, 420_000);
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
              const { blob, extension } = await whileMoving(exportCardVideo({ ...options, format: 'story' }, { scenes: card.scenes ?? [], narration: card.narration, beatPhotos, openerClip, motion: card.motion, sound: 'none', musicUrl, voice: 'none', hook: card.hook, question: card.question, readAlong: true }, progress), () => moved);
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
