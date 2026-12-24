// Optional user-provided music tracks. Drop audio files in public/music/ and list them in
// public/music/tracks.json ([{ file, label }]); they show up as selectable video sounds and are
// mixed under the voiceover. Served from the app's own origin, so no CORS issues.
// credit: what the licence asks the post to say (CC BY tracks), e.g. '"Inspired" by Kevin MacLeod (incompetech.com), CC BY 4.0'.
export type MusicTrack = { id: string; label: string; url: string; mood?: string; credit?: string };

// A sound value of `track:<file>` refers to a user track; anything else is a built-in synth mood.
export function isTrackId(sound: string): boolean {
  return sound.startsWith('track:');
}

export async function loadMusicTracks(): Promise<MusicTrack[]> {
  try {
    const base = import.meta.env.BASE_URL;
    const response = await fetch(`${base}music/tracks.json`, { cache: 'no-cache' });
    if (!response.ok) {
      return [];
    }
    const raw = (await response.json()) as Array<{ file?: string; label?: string; mood?: string; credit?: string }>;
    return raw
      .filter((track) => track && track.file)
      .map((track) => ({ id: `track:${track.file}`, label: String(track.label || track.file), url: `${base}music/${track.file}`, mood: track.mood, credit: track.credit }));
  } catch {
    return [];
  }
}

// Which real tracks suit a story's mood (tracks.json "mood"), closest first. A somber story never gets
// an upbeat track: with nothing suitable the video is voice-only (no generated tone - it sounded like a hum).
const MOOD_FAMILY: Record<string, string[]> = {
  newsroom: ['newsroom', 'documentary', 'tech', 'breaking'],
  breaking: ['breaking', 'newsroom'],
  documentary: ['documentary', 'newsroom', 'calm'],
  tech: ['tech', 'newsroom', 'documentary'],
  calm: ['calm', 'documentary'],
  uplift: ['uplift', 'afro', 'anthem'],
  afro: ['afro', 'uplift'],
  anthem: ['anthem', 'uplift'],
  lofi: ['lofi', 'calm'],
};

export function trackForMood(mood: string | undefined, tracks: MusicTrack[], seed = ''): MusicTrack | null {
  for (const want of MOOD_FAMILY[mood ?? ''] ?? []) {
    const fits = tracks.filter((track) => (track.mood ?? '').toLowerCase() === want);
    if (fits.length) {
      let hash = 0;
      for (const ch of seed) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
      return fits[hash % fits.length]; // different stories get different tracks of the same mood
    }
  }
  return null;
}

// Resolve a `track:<file>` sound to its URL using a loaded track list.
export function musicUrlFor(sound: string, tracks: MusicTrack[]): string | null {
  return tracks.find((track) => track.id === sound)?.url ?? null;
}
