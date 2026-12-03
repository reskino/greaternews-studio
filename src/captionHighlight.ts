// Which words of an on-screen caption to colour with the accent: the specifics a reader scans for
// — numbers and money ("$360m", "25%"), acronyms ("GNPC", "BoG") and names ("World Bank",
// "Hamis Ussif"). Pure, so it is unit-tested without a canvas.

const CURRENCY = /^[$€£₵¢]/;

function core(word: string) {
  return word.replace(/^[^\p{L}\p{N}$€£₵¢]+|[^\p{L}\p{N}%]+$/gu, '');
}

const isNumber = (w: string) => /\d/.test(w) || CURRENCY.test(w);
const isAcronym = (w: string) => w.length >= 2 && w.length <= 7 && /^\p{Lu}[\p{Lu}\d]*[a-z]?\p{Lu}*s?$/u.test(w) && (w.match(/\p{Lu}/gu) ?? []).length >= 2;
const isCapitalised = (w: string) => /^\p{Lu}\p{Ll}/u.test(w);

export function keyWordFlags(text: string): boolean[] {
  const words = text.split(/\s+/).filter(Boolean);
  const cores = words.map(core);
  const letters = text.replace(/[^\p{L}]/gu, '');
  const allCaps = letters.length > 0 && letters === letters.toUpperCase();
  if (allCaps) {
    return cores.map(isNumber);
  }
  // Title Case captions ("Ghana Lands A Power Deal") make every word look like a name.
  const capitalised = cores.filter(isCapitalised).length;
  const titleCase = words.length >= 4 && capitalised / words.length > 0.6;

  // The first word is capitalised anyway, so it only counts as a name when the next word is one too.
  const isName = (i: number) => !titleCase && isCapitalised(cores[i]) && i > 0;
  let flags = cores.map((w, i) => isNumber(w) || isAcronym(w) || isName(i));
  if (!titleCase && cores.length > 1 && isCapitalised(cores[0]) && isName(1)) {
    flags[0] = true;
  }
  // Highlighting more than half the caption highlights nothing — keep only the hard specifics.
  if (flags.filter(Boolean).length > Math.ceil(words.length / 2)) {
    flags = cores.map((w) => isNumber(w) || isAcronym(w));
  }
  return flags;
}
