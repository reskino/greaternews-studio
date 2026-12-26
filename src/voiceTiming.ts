// When each word is spoken, so captions and slides follow the voice.
// - The PC's voice helper sends real word times (speech-to-text) with the audio.
// - Otherwise (the web studio's voice), slide changes snap to the pauses in the audio and the words
//   between them are spread by syllables.

const key = (word: string) => word.toLowerCase().replace(/[^a-z0-9]/g, '');

/** For each script word, the index of the spoken word where it starts. speakable() turns one word
 *  into several ("$90.62" -> "ninety dollars sixty-two cents"): equal words anchor, and a changed
 *  word takes the spoken run up to the next anchor. (Twin of token_map in scripts/speakable.py.) */
export function tokenMap(src: string[], dst: string[]): number[] {
  const out: number[] = [];
  const n = src.length;
  const m = dst.length;
  if (!m) return src.map(() => 0);
  let i = 0;
  let j = 0;
  while (i < n) {
    if (j >= m) {
      out.push(m - 1);
      i += 1;
      continue;
    }
    if (src[i].toLowerCase() === dst[j].toLowerCase() || (key(src[i]) && key(src[i]) === key(dst[j]))) {
      out.push(j);
      i += 1;
      j += 1;
      continue;
    }
    let found: [number, number] | null = null;
    for (let k = i + 1; k < Math.min(n, i + 6) && !found; k += 1) {
      const kk = key(src[k]);
      if (!kk) continue;
      for (let jj = j; jj < Math.min(m, j + 30); jj += 1) {
        if (key(dst[jj]) === kk) {
          found = [k, jj];
          break;
        }
      }
    }
    if (!found) {
      for (let r = i; r < n; r += 1) out.push(Math.min(m - 1, j + Math.floor(((r - i) * (m - j)) / (n - i))));
      break;
    }
    const [k, jj] = found;
    for (let r = i; r < k; r += 1) out.push(j + Math.floor(((r - i) * (jj - j)) / (k - i)));
    i = k;
    j = jj;
  }
  return out;
}

/** Rough speaking length of a spoken word: its syllables, plus a beat for a pause after punctuation. */
export function syllables(word: string) {
  const w = word.toLowerCase().replace(/[^a-z]/g, '');
  const groups = w ? (w.match(/[aeiouy]+/g) ?? []).length : 1;
  const silentE = /[^aeiouy]e$/.test(w) && groups > 1 ? 1 : 0;
  const pause = /[.!?]$/.test(word) ? 1.2 : /[,;:]$/.test(word) ? 0.6 : 0;
  return Math.max(1, groups - silentE) + 0.3 + pause;
}

type Gap = { start: number; end: number; len: number };

/** Loudness of every 10 ms, and what counts as loud in this recording. */
function loudness(samples: Float32Array, sampleRate: number) {
  const frame = Math.max(1, Math.round(sampleRate * 0.01));
  const rms = new Float32Array(Math.floor(samples.length / frame));
  for (let f = 0; f < rms.length; f += 1) {
    let sum = 0;
    for (let s = f * frame; s < (f + 1) * frame; s += 1) sum += samples[s] * samples[s];
    rms[f] = Math.sqrt(sum / frame);
  }
  return { rms, loud: rms.slice().sort()[Math.floor(rms.length * 0.95)] ?? 0 };
}

/** Milliseconds of silence before the first sound, less a little air so that sound isn't clipped. The voices send
 *  0.2-0.7 s of it and some music tracks up to 2.7 s; a video should sound from its first frame (owner, Dec 26). */
export function leadingSilence(samples: Float32Array, sampleRate: number): number {
  const { rms, loud } = loudness(samples, sampleRate);
  return Math.max(0, rms.findIndex((v) => v > loud * 0.03) * 10 - 30);
}

/** Start time (ms) of every spoken word, from the audio alone. `segments` are the spoken words of
 *  each slide, in order; the boundaries between them are snapped to pauses in the voice (a sentence
 *  end always pauses), and the words inside a slide are spread by syllables. null if it can't tell. */
export function pauseStarts(samples: Float32Array, sampleRate: number, segments: string[][]): number[] | null {
  const { rms, loud } = loudness(samples, sampleRate);
  const frames = rms.length;
  if (frames < 50 || segments.length === 0 || !loud) return null;
  const quiet = loud * 0.08;
  let first = 0;
  while (first < frames && rms[first] <= quiet) first += 1;
  let last = frames - 1;
  while (last > first && rms[last] <= quiet) last -= 1;
  if (last - first < 50) return null;

  const gaps: Gap[] = [];
  let run = -1;
  for (let f = first; f <= last; f += 1) {
    if (rms[f] <= quiet) {
      if (run < 0) run = f;
    } else {
      if (run >= 0 && f - run >= 12) gaps.push({ start: run, end: f, len: f - run });
      run = -1;
    }
  }

  const weights = segments.map((words) => words.map(syllables));
  const segW = weights.map((ws) => ws.reduce((a, b) => a + b, 0) || 1);
  const totalW = segW.reduce((a, b) => a + b, 0);
  const rate = (last - first) / totalW; // frames per syllable, pauses included
  const B = segments.length - 1;
  if (gaps.length < B) return null;

  // Choose one pause per boundary, in order: long pauses win, and each slide's length should match
  // its words (a slide much shorter or longer than its syllables say costs).
  const segCost = (s: number, from: number, to: number) => {
    const expected = segW[s] * rate;
    const d = (to - from - expected) / (0.25 * expected + 30);
    return d * d;
  };
  const bounds: number[] = [];
  if (B > 0) {
    const G = gaps.length;
    const best: number[][] = Array.from({ length: B }, () => new Array(G).fill(-Infinity));
    const from: number[][] = Array.from({ length: B }, () => new Array(G).fill(-1));
    for (let g = 0; g < G; g += 1) best[0][g] = Math.log(gaps[g].len) - segCost(0, first, gaps[g].start);
    for (let k = 1; k < B; k += 1) {
      for (let g = k; g < G; g += 1) {
        for (let p = k - 1; p < g; p += 1) {
          if (best[k - 1][p] === -Infinity) continue;
          const v = best[k - 1][p] + Math.log(gaps[g].len) - segCost(k, gaps[p].end, gaps[g].start);
          if (v > best[k][g]) {
            best[k][g] = v;
            from[k][g] = p;
          }
        }
      }
    }
    let end = -1;
    let top = -Infinity;
    for (let g = B - 1; g < G; g += 1) {
      if (best[B - 1][g] === -Infinity) continue;
      const v = best[B - 1][g] - segCost(B, gaps[g].end, last);
      if (v > top) {
        top = v;
        end = g;
      }
    }
    if (end < 0) return null;
    const picked: number[] = [];
    for (let k = B - 1, g = end; k >= 0; k -= 1) {
      picked.unshift(g);
      g = from[k][g];
    }
    picked.forEach((g) => bounds.push(g));
  }

  const out: number[] = [];
  segments.forEach((words, s) => {
    const segStart = s === 0 ? first : gaps[bounds[s - 1]].end;
    const segEnd = s === B ? last : gaps[bounds[s]].start;
    let acc = 0;
    words.forEach((_, w) => {
      out.push(Math.round((segStart + ((segEnd - segStart) * acc) / segW[s]) * 10));
      acc += weights[s][w];
    });
  });
  return out;
}
