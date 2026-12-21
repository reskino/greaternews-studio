// Text the voice engine reads correctly — the browser twin of scripts/speakable.py (keep the two in
// step). The Groq voice garbles digits ("11th" came out as "one, one thank this", "2.2-kilometre" as
// "twenty-two"), so the narration's numbers, money, percentages, ordinals, dates, years, scores and
// units are spelled out before it is voiced. The on-screen captions keep the digits.

const ONES = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven', 'twelve',
  'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen'];
const TENS = ['', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety'];
const SCALES: Array<[number, string]> = [[1e12, 'trillion'], [1e9, 'billion'], [1e6, 'million'], [1000, 'thousand']];
const ORDINAL_FIX: Record<string, string> = { one: 'first', two: 'second', three: 'third', five: 'fifth', eight: 'eighth', nine: 'ninth', twelve: 'twelfth' };
const NUM = String.raw`\d[\d,]*(?:\.\d+)?`;
const MONTHS = 'January|February|March|April|May|June|July|August|September|October|November|December';
const SCALE_WORDS: Record<string, string> = { bn: 'billion', billion: 'billion', b: 'billion', m: 'million', mn: 'million', million: 'million',
  k: 'thousand', thousand: 'thousand', tn: 'trillion', trillion: 'trillion' };
const CURRENCIES: Array<[string, string, string]> = [
  [String.raw`(?:GH¢|GH₵|GHS\s?|GHC\s?|¢|₵)`, 'cedis', 'pesewas'],
  [String.raw`(?:US\$|USD\s?|\$)`, 'dollars', 'cents'],
  [String.raw`(?:€|EUR\s?)`, 'euros', 'cents'],
  [String.raw`(?:£|GBP\s?)`, 'pounds', 'pence'],
];

function under100(n: number) {
  return n < 20 ? ONES[n] : TENS[Math.floor(n / 10)] + (n % 10 ? `-${ONES[n % 10]}` : '');
}

function under1000(n: number) {
  const hundreds = Math.floor(n / 100);
  const rest = n % 100;
  if (!hundreds) return under100(rest);
  return `${ONES[hundreds]} hundred${rest ? ` and ${under100(rest)}` : ''}`;
}

export function intWords(n: number): string {
  if (n < 0) return `minus ${intWords(-n)}`;
  if (n < 1000) return under1000(n);
  const parts: string[] = [];
  let rest = n;
  for (const [value, name] of SCALES) {
    if (rest >= value) {
      parts.push(`${intWords(Math.floor(rest / value))} ${name}`);
      rest %= value;
    }
  }
  if (rest) parts.push((rest < 100 ? 'and ' : '') + under1000(rest));
  return parts.join(' ');
}

export function numberWords(text: string) {
  const clean = text.replace(/,/g, '');
  if (clean.includes('.')) {
    const [whole, frac] = clean.split('.', 2);
    return `${intWords(Number(whole || 0))} point ${[...frac].filter((d) => /\d/.test(d)).map((d) => ONES[Number(d)]).join(' ')}`;
  }
  return intWords(Number(clean));
}

export function ordinalWords(n: number) {
  const words = intWords(n);
  const cut = words.lastIndexOf(' ');
  const head = cut >= 0 ? words.slice(0, cut + 1) : '';
  let last = cut >= 0 ? words.slice(cut + 1) : words;
  if (last.includes('-')) {
    const [a, b] = [last.slice(0, last.lastIndexOf('-')), last.slice(last.lastIndexOf('-') + 1)];
    last = `${a}-${ORDINAL_FIX[b] ?? `${b}th`}`;
  } else if (last.endsWith('y')) {
    last = `${last.slice(0, -1)}ieth`;
  } else {
    last = ORDINAL_FIX[last] ?? `${last}th`;
  }
  return head + last;
}

export function yearWords(n: number) {
  if (n >= 2000 && n <= 2009) return `two thousand${n % 10 ? ` and ${ONES[n % 10]}` : ''}`;
  const hi = Math.floor(n / 100);
  const lo = n % 100;
  return `${under100(hi)} ${lo === 0 ? 'hundred' : lo < 10 ? `oh ${ONES[lo]}` : under100(lo)}`;
}

function money(amount: string, scale: string | undefined, unit: string, sub: string, after: string) {
  if (scale) return `${numberWords(amount)} ${SCALE_WORDS[scale.toLowerCase()]} ${unit}`;
  const clean = amount.replace(/,/g, '');
  const single = unit.endsWith('s') ? unit.slice(0, -1) : unit;
  if (clean.includes('.')) {
    const [whole, frac] = clean.split('.', 2);
    const cents = Number(`${frac}0`.slice(0, 2));
    return `${intWords(Number(whole || 0))} ${unit}${cents ? ` ${intWords(cents)} ${sub}` : ''}`;
  }
  if (Number(clean) === 1 || /^\s*(note|coin|bill)s?\b/i.test(after)) return `${intWords(Number(clean))} ${single}`;
  return `${intWords(Number(clean))} ${unit}`;
}

/** Spell out what the voice engine misreads; the words of the sentence are left alone. */
export function speakable(text: string) {
  let t = text ?? '';
  for (const [symbol, unit, sub] of CURRENCIES) {
    t = t.replace(new RegExp(`${symbol}\\s?(${NUM})(?:\\s?(bn|billion|tn|trillion|mn|million|m|k|thousand|b)\\b)?`, 'gi'),
      (_m, amount: string, scale: string | undefined, offset: number, whole: string) =>
        money(amount, scale, unit, sub, whole.slice(offset + _m.length, offset + _m.length + 8)));
  }
  t = t.replace(new RegExp(`\\b(${MONTHS})\\s+(\\d{1,2})\\b(?!,?\\d)`, 'g'), (_m, month: string, day: string) => `${month} ${ordinalWords(Number(day))}`);
  t = t.replace(new RegExp(`\\b(\\d{1,2})\\s+(${MONTHS})\\b`, 'g'), (_m, day: string, month: string) => `the ${ordinalWords(Number(day))} of ${month}`);
  t = t.replace(/\bthe\s+the\s+/gi, 'the ');
  t = t.replace(/\b((?:19|20)\d\d)\s?[-–]\s?(\d\d)\b/g, (_m, y: string, yy: string) => `${yearWords(Number(y))} to ${under100(Number(yy))}`);
  t = t.replace(new RegExp(`(${NUM})\\s?(?:%|per\\s?cent\\b|percent\\b)`, 'g'), (_m, n: string) => `${numberWords(n)} percent`);
  t = t.replace(/\b(\d+)(st|nd|rd|th)\b/g, (_m, n: string) => ordinalWords(Number(n)));
  t = t.replace(/\b(\d{1,2})\s?-\s?(\d{1,2})\b(?!\s?(?:km|kilomet|percent|%))/g,
    (_m, a: string, b: string) => `${intWords(Number(a))} ${b === '0' ? 'nil' : intWords(Number(b))}`);
  t = t.replace(new RegExp(`(${NUM})\\s?(-?)\\s?(km|kilometres?|kilometers?)\\b`, 'gi'), (_m, n: string, dash: string) => `${numberWords(n)} kilometre${dash ? '' : 's'}`);
  t = t.replace(new RegExp(`(${NUM})\\s?(kg|kilogrammes?|kilograms?)\\b`, 'gi'), (_m, n: string) => `${numberWords(n)} kilograms`);
  t = t.replace(new RegExp(`(${NUM})\\s?(MW)\\b`, 'g'), (_m, n: string) => `${numberWords(n)} megawatts`);
  t = t.replace(/\b(\d{1,2})(?::(\d{2}))?\s?(am|pm|a\.m\.|p\.m\.)/gi, (_m, h: string, min: string | undefined, ap: string) =>
    `${intWords(Number(h))}${min && min !== '00' ? ` ${intWords(Number(min))}` : ''}${ap.toLowerCase().startsWith('a') ? ' a.m.' : ' p.m.'}`);
  t = t.replace(/\b(1[89]\d\d|20\d\d)\b(?![,.]\d)/g, (_m, y: string) => yearWords(Number(y)));
  t = t.replace(new RegExp(NUM, 'g'), (m) => numberWords(m));
  t = t.replace(/&/g, ' and ').replace(/ vs\.? /g, ' versus ');
  return t.replace(/\s{2,}/g, ' ').trim();
}
