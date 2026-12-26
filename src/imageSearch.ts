import { looksDrawn } from './photoLook';
import { PROXY, proxyFetch, proxyUrl } from './proxy';

/** A Wikimedia API answer, asked for again while their servers are busy. A busy search replies 200 with an
 *  `error` inside; that read as "no such photo", and the video lost a free licensed picture. */
export async function wikimedia<T>(url: string, tries = 3, pauseMs = 2500): Promise<T> {
  for (let attempt = 1; ; attempt += 1) {
    // A stalled request must never hang a render (2026-11-26: one lookup froze the whole run).
    const response = await fetch(url, { signal: AbortSignal.timeout(15000) });
    let problem = `HTTP ${response.status}`;
    if (response.ok) {
      const data = (await response.json()) as T & { error?: { code?: string } };
      if (!data.error) return data;
      problem = `Wikimedia: ${data.error.code ?? 'error'}`;
    } else if (response.status !== 429 && response.status < 500) {
      throw new Error(problem);
    }
    if (attempt >= tries) throw new Error(problem);
    await new Promise((resolve) => setTimeout(resolve, pauseMs * attempt));
  }
}

export type ImageResult = {
  id: string;
  title: string;
  thumbUrl: string;
  fullUrl: string;
  license: string;
  author: string;
  sourcePage: string;
  provider: 'Wikimedia Commons' | 'Openverse' | 'Google';
};

type CommonsPage = {
  pageid: number;
  index?: number;
  title?: string;
  imageinfo?: Array<{
    thumburl?: string;
    url?: string;
    descriptionurl?: string;
    extmetadata?: {
      LicenseShortName?: { value?: string };
      Artist?: { value?: string };
    };
  }>;
};

type OpenverseItem = {
  id: string;
  title?: string;
  thumbnail?: string;
  url?: string;
  license?: string;
  license_version?: string;
  creator?: string;
  foreign_landing_url?: string;
};

const STOPWORDS = new Set([
  'the', 'a', 'an', 'in', 'of', 'to', 'for', 'on', 'at', 'with', 'and', 'or', 'as', 'by', 'is', 'are', 'was', 'were',
  'has', 'have', 'had', 'be', 'been', 'his', 'her', 'its', 'their', 'this', 'that', 'these', 'those', 'from', 'into',
  'over', 'after', 'before', 'about', 'against', 'says', 'said', 'will', 'would', 'could', 'should', 'not', 'no',
  'new', 'more', 'most', 'key', 'top', 'amid', 'per', 'via', 'off', 'out', 'up', 'down', 'who', 'what', 'when',
  'where', 'why', 'how', 'gone', 'goes', 'going', 'get', 'gets', 'got', 'it', 'he', 'she', 'they', 'we', 'you',
]);

const categoryQueries: Record<string, string> = {
  'Ghana politics & governance': 'Ghana parliament Accra',
  'Ghana business & economy': 'Ghana cedi Accra market',
  Sports: 'Ghana Black Stars football',
  'Entertainment & culture': 'Ghana festival culture',
  'World news': 'Africa map news globe',
  'Tech / trending': 'technology digital abstract',
};

const ghanaCategories = new Set(['Ghana politics & governance', 'Ghana business & economy', 'Sports', 'Entertainment & culture']);
const ghanaMarkers = /\b(ghana|ghanaian|accra|kumasi|tamale|takoradi|cedi|gpl|gfa)\b/i;

// Ghana newsroom acronyms — searching the expansion finds the right entity instead of
// whatever Wikipedia fuzzy-matches the letters to (e.g. "BoG" → "Bog", the swamp).
const ghanaAcronyms: Record<string, string> = {
  bog: 'Bank of Ghana',
  gfa: 'Ghana Football Association',
  gpl: 'Ghana Premier League',
  gra: 'Ghana Revenue Authority',
  ges: 'Ghana Education Service',
  ghs: 'Ghana Health Service',
  ecg: 'Electricity Company of Ghana',
  nca: 'National Communications Authority Ghana',
  npa: 'National Petroleum Authority Ghana',
  gnpc: 'Ghana National Petroleum Corporation',
  cocobod: 'Ghana Cocoa Board',
  knust: 'Kwame Nkrumah University of Science and Technology',
  npp: 'New Patriotic Party',
  ndc: 'National Democratic Congress Ghana',
  ecowas: 'Economic Community of West African States',
  au: 'African Union',
  imf: 'International Monetary Fund',
  // Authorities, ministries, and public bodies frequently named in Ghana news.
  dvla: 'Driver and Vehicle Licensing Authority Ghana',
  gis: 'Ghana Immigration Service',
  gps: 'Ghana Police Service',
  gaf: 'Ghana Armed Forces',
  gnfs: 'Ghana National Fire Service',
  gpha: 'Ghana Ports and Harbours Authority',
  gwcl: 'Ghana Water Company Limited',
  vra: 'Volta River Authority',
  ssnit: 'Social Security and National Insurance Trust',
  nhia: 'National Health Insurance Authority Ghana',
  nhis: 'National Health Insurance Scheme Ghana',
  eoco: 'Economic and Organised Crime Office Ghana',
  gtec: 'Ghana Tertiary Education Commission',
  gse: 'Ghana Stock Exchange',
  gcb: 'GCB Bank Ghana',
  fda: 'Food and Drugs Authority Ghana',
  gsa: 'Ghana Standards Authority',
  nia: 'National Identification Authority Ghana',
  ug: 'University of Ghana',
  ucc: 'University of Cape Coast',
  moh: 'Ministry of Health Ghana',
  mof: 'Ministry of Finance Ghana',
  moe: 'Ministry of Education Ghana',
};

// Titles that mean "the person who leads <org>" — the query wants a face, but a free
// photo of a current Ghanaian office-holder rarely exists, so we depict the org instead.
const roleWords = new Set([
  'ceo', 'boss', 'md', 'director', 'director-general', 'dg', 'head', 'chief', 'executive',
  'minister', 'president', 'chairman', 'chairperson', 'chair', 'governor', 'commissioner',
  'administrator', 'mp', 'igp', 'gm', 'ag', 'spokesperson',
]);

// Acronyms that collide with a better-known foreign body — when the Ghana reading is meant,
// these terms in a result mean it's the wrong one and should be filtered out.
const acronymClashes: Record<string, string[]> = {
  dvla: ['Swansea', 'Dundee', 'United Kingdom', 'England', 'Wales', 'British', 'DVLA.gov.uk'],
  fda: ['United States', 'U.S.', 'Silver Spring', 'Maryland', 'FDA.gov'],
  gps: ['satellite', 'navigation', 'Global Positioning'],
};

const sensitiveMarkers = /\b(dead|death|died|killed|murder|rape|raped|victim|accident|suicide|corpse|bodies|body|minor|abuse|defil(e|ed|ing)|molest)s?\b/i;
// Crime / court stories: depict the justice system, never the people involved.
const justiceStoryMarkers = /\b(jail(ed)?|sentenc|court|convict|guilty|charg(e|ed)|trial|arrest|prosecut|remand|verdict|fraud|theft|robbery|assault|galamsey|smuggl)s?\b/i;
// Safe, non-identifying justice/newsroom imagery for any sensitive crime/court/tragedy story.
const NEUTRAL_JUSTICE_QUERIES = ['court gavel', 'courthouse building', 'scales of justice', 'Ghana Police Service', 'prison'];

// For the render pipeline: a neutral justice photo subject when a headline is a crime/court/tragedy
// story (so auto-generated cards never depict the people involved), else null.
export function neutralJusticeQuery(headline: string): string | null {
  return sensitiveMarkers.test(headline) || justiceStoryMarkers.test(headline) ? 'court gavel justice' : null;
}

// A disambiguated, Ghana-aware plan for finding a licensed photo. Produced either by the
// Claude resolver (aiResolver.ts) or the key-free heuristic below; both feed the same search.
export type SearchPlan = {
  raw: string;
  interpretation: string;
  entity: string;
  person: string;
  country: string;
  searchQueries: string[];
  excludeTerms: string[];
  sensitive: boolean;
  source: 'ai' | 'heuristic';
};

// Key-free query understanding: expand Ghana acronyms, recognise "<org> <role>" queries,
// bias to Ghana, and flag the wrong-country matches to filter. Always available; also the
// fallback when the Claude resolver isn't reachable.
export function buildHeuristicPlan(query: string): SearchPlan {
  const raw = query.trim();
  const tokens = raw.split(/\s+/).filter(Boolean);
  const expand = (token: string) => ghanaAcronyms[token.toLowerCase()] ?? token;

  const roleIndex = tokens.findIndex((token) => roleWords.has(token.toLowerCase()));
  const hasRole = roleIndex > 0; // a leading role word (e.g. "President Mahama") is a name, not "<org> role"
  const orgTokens = hasRole ? tokens.slice(0, roleIndex) : tokens;
  const orgExpanded = orgTokens.map(expand).join(' ').trim();
  const orgRaw = orgTokens.join(' ').trim();

  const knownGhana = ghanaMarkers.test(raw) || orgTokens.some((token) => ghanaAcronyms[token.toLowerCase()]);
  const country = knownGhana ? 'Ghana' : '';
  const entity = orgExpanded || raw;

  const queries: string[] = [];
  const push = (candidate: string) => {
    const trimmed = candidate.trim();
    if (trimmed && !queries.includes(trimmed)) {
      queries.push(trimmed);
    }
  };

  if (hasRole) {
    push(orgExpanded);
    if (country && !orgExpanded.includes('Ghana')) push(`${orgExpanded} ${country}`);
    push(`${orgExpanded} headquarters`);
    push(`${orgExpanded} logo`);
  } else {
    push(orgExpanded);
    if (country && !orgExpanded.includes('Ghana')) push(`${orgExpanded} ${country}`);
  }
  if (orgRaw && orgRaw !== orgExpanded) push(orgRaw);

  const excludeTerms: string[] = [];
  for (const token of orgTokens) {
    const clash = acronymClashes[token.toLowerCase()];
    if (clash) excludeTerms.push(...clash);
  }

  const sensitive = sensitiveMarkers.test(raw);
  const interpretation = hasRole
    ? `${orgExpanded}${country ? ` (${country})` : ''} — showing the organisation; a free photo of the current office-holder may not exist`
    : `${entity}${country ? ` (${country})` : ''}`;

  return {
    raw,
    interpretation,
    entity,
    person: '',
    country,
    searchQueries: queries.length ? queries : [raw],
    excludeTerms,
    sensitive,
    source: 'heuristic',
  };
}

// Drop results whose title or author reveals a wrong-country / wrong-entity match.
export function filterByExcludeTerms(results: ImageResult[], excludeTerms: string[]) {
  if (excludeTerms.length === 0) {
    return results;
  }
  const needles = excludeTerms.map((term) => term.toLowerCase());
  return results.filter((result) => {
    const haystack = `${result.title} ${result.author}`.toLowerCase();
    return !needles.some((needle) => haystack.includes(needle));
  });
}

// Consecutive capitalized-word runs name the people, places, and organizations in a headline.
// The person a headline quotes ("… – Hopeson Adorye", "…: Mahama says") is usually the best photo.
const SPEAKER_TAIL = /[–—-]\s*((?:[A-Z][\p{L}'.-]+\s+){0,3}[A-Z][\p{L}'.-]+)\s*$/u;
const ACRONYM = /^[A-Z]{2,7}s?$/;

export function extractEntities(headline: string): string[] {
  const tail = headline.match(SPEAKER_TAIL)?.[1]?.trim();
  // The attribution can be an organisation acronym ("… - BoG"): expand it like any other acronym.
  const speaker = tail ? (ghanaAcronyms[tail.toLowerCase()] ?? tail) : undefined;
  const body = speaker ? headline.replace(SPEAKER_TAIL, '') : headline;
  const words = body
    .replace(/[^\p{L}\p{N}\s'-]/gu, ' ')
    .split(/\s+/)
    .filter(Boolean);
  // Title-case headlines capitalise ordinary words too: a capitalised word that ALSO appears in
  // lowercase in the same headline ("Collapsed … collapsed banks") is not a name.
  const lowercaseWords = new Set(words.filter((word) => /^[a-z]/.test(word)).map((word) => word.toLowerCase()));
  const generic = (word: string) => STOPWORDS.has(word.toLowerCase()) || lowercaseWords.has(word.toLowerCase());

  const runs: string[] = [];
  const acronyms: string[] = [];
  let run: string[] = [];
  const flush = (index: number) => {
    // The first headline word is capitalized by convention; only keep a leading single word if it looks like a name elsewhere too.
    if (run.length > 1 || (run.length === 1 && index - run.length > 0)) {
      runs.push(run.join(' '));
    }
    run = [];
  };

  words.forEach((word, index) => {
    if (ACRONYM.test(word)) {
      // "NPP Collapsed" must not become one phrase: an acronym stands alone and is expanded
      // (NPP -> New Patriotic Party), so a search can't read it as "nuclear power plant".
      flush(index);
      acronyms.push(ghanaAcronyms[word.toLowerCase()] ?? word);
      return;
    }
    if (/^[A-Z]/.test(word) && !generic(word)) {
      run.push(word);
    } else {
      flush(index);
    }
  });
  flush(words.length);

  const expanded = runs.map((entity) => ghanaAcronyms[entity.toLowerCase()] ?? entity);
  const ordered = [...(speaker ? [speaker] : []), ...expanded.filter((entity) => entity.includes(' ')),
    ...acronyms, ...expanded.filter((entity) => !entity.includes(' '))];
  return [...new Set(ordered)].filter((entity) => entity.length > 2).slice(0, 3);
}

type WikiSearchPage = {
  title?: string;
  pageimage?: string;
  index?: number; // search rank (1 = best match); the API returns pages keyed by id, NOT in rank order
};

// The API returns `query.pages` as an object keyed by page id, and JS iterates integer keys in
// ascending numeric order — so without this sort, results come back oldest-page-first, not
// best-match-first. (That ordering once put Yul Edochie's photo on a Pete Edochie obituary.)
function byRank<T extends { index?: number }>(pages: T[]): T[] {
  return [...pages].sort((a, b) => (a.index ?? Number.MAX_SAFE_INTEGER) - (b.index ?? Number.MAX_SAFE_INTEGER));
}

const LOOKALIKE_MARKERS = /\b(look-?alikes?|impersonat\w*|cosplay\w*|wax figure|parody)\b/i;

function normalizeForMatch(text: string) {
  return text
    .normalize('NFD')
    .replace(/\p{M}/gu, '')
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim();
}

// Keyword-search results (Commons / Openverse) for an auto-posted card must actually be OF the
// query: every significant query word has to appear in the image title (so "Yul Edochie.JPG" or a
// relative never stands in for "Pete Edochie"), and lookalike/impersonator photos are rejected.
export function titleMatchesQuery(title: string, query: string): boolean {
  if (LOOKALIKE_MARKERS.test(title)) {
    return false;
  }
  const haystack = ` ${normalizeForMatch(title)} `;
  const needles = normalizeForMatch(query)
    .split(' ')
    .filter((word) => word.length > 1 && !STOPWORDS.has(word));
  return needles.length > 0 && needles.every((word) => haystack.includes(word));
}

// The top Wikipedia article only counts when it is ABOUT something the query names: every word of its
// title (without a "(disambiguation)" part) is in the query. "Kyiv" for "Kyiv skyline, Ukraine" and
// "Bank of Ghana" for "Bank of Ghana headquarters, Accra" pass; "Nairobi National Park" for "Nairobi
// skyline, Kenya" does not (its lead photo is lions, which reached a Dec 24 Ebola video).
export function articleNamedByQuery(articleTitle: string, query: string): boolean {
  const haystack = ` ${normalizeForMatch(query)} `;
  const words = normalizeForMatch(articleTitle.replace(/\([^)]*\)/g, ' '))
    .split(' ')
    .filter((word) => word.length > 1 && !STOPWORDS.has(word));
  return words.length > 0 && words.every((word) => haystack.includes(` ${word}`));
}

type CommonsFilePage = {
  title?: string;
  missing?: string;
  imageinfo?: Array<{
    thumburl?: string;
    url?: string;
    descriptionurl?: string;
    extmetadata?: {
      LicenseShortName?: { value?: string };
      Artist?: { value?: string };
    };
  }>;
};

// Wikipedia's lead image for an entity is usually the canonical photo of that person, place, or organization.
// Files that only exist on English Wikipedia (fair use) are filtered out by the Commons license lookup.
// Results come back in search-rank order. `topOnly` keeps just the best-matching article: if THAT
// article has no free image we return nothing rather than a runner-up article's image (which is
// how a relative, namesake, or an unrelated page's photo ends up on a card).
export async function searchWikipediaImages(query: string, opts: { topOnly?: boolean } = {}): Promise<ImageResult[]> {
  const searchParams = new URLSearchParams({
    action: 'query',
    generator: 'search',
    gsrsearch: query,
    gsrlimit: '4',
    prop: 'pageimages',
    piprop: 'name',
    format: 'json',
    origin: '*',
  });

  const searchData = await wikimedia<{ query?: { pages?: Record<string, WikiSearchPage> } }>(`https://en.wikipedia.org/w/api.php?${searchParams.toString()}`);
  const ranked = byRank(Object.values(searchData.query?.pages ?? {}));
  const pages = (opts.topOnly ? ranked.slice(0, 1).filter((page) => articleNamedByQuery(page.title ?? '', query)) : ranked)
    .filter((page) => page.pageimage && page.title);
  if (pages.length === 0) {
    return [];
  }

  // File title -> article title, in rank order (Map preserves insertion order).
  const entityByFile = new Map(pages.map((page) => [`File:${(page.pageimage ?? '').replace(/_/g, ' ')}`, page.title ?? '']));
  const licenseParams = new URLSearchParams({
    action: 'query',
    titles: [...entityByFile.keys()].join('|'),
    prop: 'imageinfo',
    iiprop: 'url|extmetadata',
    iiurlwidth: '400',
    format: 'json',
    origin: '*',
  });

  const licenseData = await wikimedia<{
    query?: { pages?: Record<string, CommonsFilePage>; normalized?: Array<{ from: string; to: string }> };
  }>(`https://commons.wikimedia.org/w/api.php?${licenseParams.toString()}`);

  // Re-impose the search rank: this response is keyed by Commons page id, not in our order.
  const pageByTitle = new Map(Object.values(licenseData.query?.pages ?? {}).map((page) => [page.title ?? '', page]));
  const normalizedTitle = new Map((licenseData.query?.normalized ?? []).map((entry) => [entry.from, entry.to]));

  return [...entityByFile.keys()].flatMap((fileTitle) => {
    const page = pageByTitle.get(normalizedTitle.get(fileTitle) ?? fileTitle);
    if (!page || page.missing !== undefined) {
      return [];
    }

    const info = page.imageinfo?.[0];
    if (!info?.url) {
      return [];
    }

    const entity = entityByFile.get(fileTitle) ?? (page.title ?? '').replace(/^File:/, '');
    const parsedLicense = new DOMParser().parseFromString(info.extmetadata?.LicenseShortName?.value ?? '', 'text/html');
    const parsedArtist = new DOMParser().parseFromString(info.extmetadata?.Artist?.value ?? '', 'text/html');

    return [
      {
        id: `wiki-${page.title}`,
        title: `${entity} (Wikipedia lead image)`,
        thumbUrl: info.thumburl ?? info.url,
        fullUrl: info.url,
        license: (parsedLicense.body.textContent ?? '').trim() || 'See source',
        author: (parsedArtist.body.textContent ?? '').replace(/\s+/g, ' ').trim() || 'Unknown',
        sourcePage: info.descriptionurl ?? '',
        provider: 'Wikimedia Commons' as const,
      },
    ];
  });
}

export function dedupeResults(results: ImageResult[]) {
  const seen = new Set<string>();
  return results.filter((result) => {
    if (seen.has(result.fullUrl)) {
      return false;
    }
    seen.add(result.fullUrl);
    return true;
  });
}

export type StoryImageSearch = {
  results: ImageResult[];
  queries: string[];
};

// Multi-strategy story image search: entity lead images from Wikipedia first (most likely to be
// "the correct photo of the thing"), then Commons and Openverse keyword matches, then a category anchor.
export async function findStoryImages(headline: string, category: string): Promise<StoryImageSearch> {
  // Crime / court / tragedy stories: never depict a person, victim, minor, or the act itself.
  // Steer to neutral justice symbolism (courthouse, gavel, scales, police) instead of a name or
  // the category's parliament/entity anchor.
  if (sensitiveMarkers.test(headline) || justiceStoryMarkers.test(headline)) {
    const settled = await Promise.allSettled([
      ...NEUTRAL_JUSTICE_QUERIES.map((query) => searchCommons(query)),
      searchOpenverse('gavel justice court'),
      searchOpenverse('courthouse'),
    ]);
    const results = dedupeResults(settled.flatMap((result) => (result.status === 'fulfilled' ? result.value : []))).slice(0, 18);
    return { results, queries: NEUTRAL_JUSTICE_QUERIES };
  }

  const entities = extractEntities(headline);
  const anchor = categoryQueries[category] ?? '';
  const needsGhanaBias = ghanaCategories.has(category) && !ghanaMarkers.test(headline);

  const tasks: Array<{ weight: number; run: () => Promise<ImageResult[]> }> = [];

  for (const entity of entities) {
    tasks.push({ weight: 3, run: () => searchWikipediaImages(entity) });
    tasks.push({ weight: 2, run: () => searchCommons(entity) });
  }
  if (needsGhanaBias && entities[0]) {
    tasks.push({ weight: 3, run: () => searchWikipediaImages(`${entities[0]} Ghana`) });
  }
  if (entities[0]) {
    tasks.push({ weight: 1.5, run: () => searchOpenverse(entities[0]) });
  }
  if (anchor) {
    tasks.push({ weight: 1, run: () => searchCommons(anchor) });
  }

  const settled = await Promise.allSettled(tasks.map((task) => task.run()));

  const headlineTerms = new Set(
    headline
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s]/gu, ' ')
      .split(/\s+/)
      .filter((word) => word.length > 3 && !STOPWORDS.has(word)),
  );

  const scored = settled.flatMap((result, index) => {
    if (result.status !== 'fulfilled') {
      return [];
    }

    return result.value.map((image) => {
      const titleWords = image.title.toLowerCase().split(/\s+/);
      const overlap = titleWords.filter((word) => headlineTerms.has(word)).length;
      return { image, score: tasks[index].weight + overlap * 0.4 };
    });
  });

  const results = dedupeResults(scored.sort((a, b) => b.score - a.score).map((entry) => entry.image)).slice(0, 18);
  const queries = [...entities, ...(needsGhanaBias && entities[0] ? [`${entities[0]} Ghana`] : []), ...(anchor ? [anchor] : [])];

  return { results, queries };
}

function stripTags(html: string) {
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  return (parsed.body.textContent ?? '').replace(/\s+/g, ' ').trim();
}

export async function searchCommons(query: string): Promise<ImageResult[]> {
  const params = new URLSearchParams({
    action: 'query',
    generator: 'search',
    gsrsearch: `filetype:bitmap ${query}`,
    gsrnamespace: '6',
    gsrlimit: '9',
    prop: 'imageinfo',
    iiprop: 'url|extmetadata',
    iiurlwidth: '400',
    format: 'json',
    origin: '*',
  });

  const data = await wikimedia<{ query?: { pages?: Record<string, CommonsPage> } }>(`https://commons.wikimedia.org/w/api.php?${params.toString()}`);
  const pages = byRank(Object.values(data.query?.pages ?? {}));

  return pages.flatMap((page) => {
    const info = page.imageinfo?.[0];
    if (!info?.url) {
      return [];
    }

    return [
      {
        id: `commons-${page.pageid}`,
        title: (page.title ?? '').replace(/^File:/, ''),
        thumbUrl: info.thumburl ?? info.url,
        fullUrl: info.url,
        license: stripTags(info.extmetadata?.LicenseShortName?.value ?? '') || 'See source',
        author: stripTags(info.extmetadata?.Artist?.value ?? '') || 'Unknown',
        sourcePage: info.descriptionurl ?? '',
        provider: 'Wikimedia Commons' as const,
      },
    ];
  });
}

export async function searchOpenverse(query: string): Promise<ImageResult[]> {
  const response = await fetch(`https://api.openverse.org/v1/images/?q=${encodeURIComponent(query)}&page_size=9`);
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }

  const data = (await response.json()) as { results?: OpenverseItem[] };

  return (data.results ?? []).flatMap((item) => {
    if (!item.url) {
      return [];
    }

    return [
      {
        id: `openverse-${item.id}`,
        title: item.title ?? 'Untitled',
        thumbUrl: item.thumbnail ?? item.url,
        fullUrl: item.url,
        license: `CC ${(item.license ?? '').toUpperCase()} ${item.license_version ?? ''}`.trim(),
        author: item.creator ?? 'Unknown',
        sourcePage: item.foreign_landing_url ?? '',
        provider: 'Openverse' as const,
      },
    ];
  });
}

type GoogleImageItem = {
  title?: string;
  link?: string;
  displayLink?: string;
  mime?: string;
  image?: { thumbnailLink?: string; contextLink?: string };
};

// Broad web image search via Google Programmable Search (Custom Search JSON API). Covers the
// millions of images the free-licensed repos don't — e.g. Ghanaian public figures. Results are
// general web images (usually copyrighted), so they're labelled "verify rights" and credited to
// their source domain; confirm you may use one before publishing. Returns [] when unconfigured.
export async function searchGoogleImages(query: string): Promise<ImageResult[]> {
  const key = import.meta.env.VITE_GOOGLE_CSE_KEY;
  const cx = import.meta.env.VITE_GOOGLE_CSE_CX;
  if (!key || !cx) {
    return [];
  }

  const params = new URLSearchParams({
    key,
    cx,
    q: query,
    searchType: 'image',
    num: '9',
    safe: 'active',
  });

  const response = await fetch(`https://www.googleapis.com/customsearch/v1?${params.toString()}`);
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }

  const data = (await response.json()) as { items?: GoogleImageItem[] };
  return (data.items ?? []).flatMap((item, index) => {
    if (!item.link) {
      return [];
    }
    return [
      {
        id: `google-${index}-${item.link}`,
        title: item.title ?? 'Web image',
        thumbUrl: item.image?.thumbnailLink ?? item.link,
        fullUrl: item.link,
        license: '⚠ Web — verify rights',
        author: item.displayLink ?? 'web',
        sourcePage: item.image?.contextLink ?? item.link,
        provider: 'Google' as const,
      },
    ];
  });
}

type SerperImage = {
  title?: string;
  imageUrl?: string;
  thumbnailUrl?: string;
  source?: string;
  domain?: string;
  link?: string;
};

// Broad web image search via Serper.dev (real Google Images). The live studio asks its worker, which
// holds the key; the PC's own build has a key of its own and asks Serper directly. Returns [] when
// unconfigured. Results are general web images (usually copyrighted), so they're
// labelled "verify rights" and credited to their source domain. gl=gh biases to Ghana.
export async function searchSerperImages(query: string): Promise<ImageResult[]> {
  let response = PROXY ? await proxyFetch(proxyUrl('images', { q: query })).catch(() => null) : null;
  const key = import.meta.env.VITE_SERPER_API_KEY;
  if (!response?.ok && key) {
    response = await fetch('https://google.serper.dev/images', {
      method: 'POST',
      headers: { 'X-API-KEY': key, 'Content-Type': 'application/json' },
      body: JSON.stringify({ q: query, num: 10, gl: 'gh' }),
    });
  }
  if (!response) {
    return [];
  }
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }

  const data = (await response.json()) as { images?: SerperImage[] };
  return (data.images ?? []).flatMap((item, index) => {
    if (!item.imageUrl) {
      return [];
    }
    return [
      {
        id: `serper-${index}-${item.imageUrl}`,
        title: item.title ?? 'Web image',
        thumbUrl: item.thumbnailUrl ?? item.imageUrl,
        fullUrl: item.imageUrl,
        license: '⚠ Web — verify rights',
        author: item.source ?? item.domain ?? 'web',
        sourcePage: item.link ?? item.imageUrl,
        provider: 'Google' as const,
      },
    ];
  });
}

export function loadImage(url: string, crossOrigin = true, timeoutMs = 30000) {
  return new Promise<HTMLImageElement>((resolve, reject) => {
    const image = new Image();
    if (crossOrigin) {
      image.crossOrigin = 'anonymous';
    }
    // A server that never answers must not hang the caller (it froze the 2026-11-26 render runs).
    const timer = window.setTimeout(() => {
      image.src = '';
      reject(new Error('Image load timed out'));
    }, timeoutMs);
    image.onload = () => {
      window.clearTimeout(timer);
      resolve(image);
    };
    image.onerror = () => {
      window.clearTimeout(timer);
      reject(new Error('Image failed to load'));
    };
    image.src = url;
  });
}

export async function loadImageWithProxyFallback(url: string) {
  try {
    return await loadImage(url);
  } catch {
    return loadImage(`https://images.weserv.nl/?url=${encodeURIComponent(url)}`);
  }
}

// Best licensed photo for an editorial query: Wikipedia lead images first (the canonical
// photo of the entity), then Commons keyword matches. Returns the loaded image plus the
// attribution line that must appear on the card.
// Freely-licensed tier (Wikipedia lead image, Commons, Openverse). Safe to reuse, credit stamped.
// A clean author for a credit. Commons sometimes repeats the field ("Unknown authorUnknown author") or has no
// real name; those are credited to Wikimedia Commons. A web address becomes its site name, and square brackets
// around a name go (the editor took "[Olya Usova]" for text left over from a template, Dec 26).
export function authorName(raw: string): string {
  let author = (raw ?? '').replace(/\s+/g, ' ').trim().replace(/^\[([^[\]]+)\]$/, '$1').trim();
  const half = author.length / 2;
  if (author.length > 1 && author.length % 2 === 0 && author.slice(0, half) === author.slice(half)) {
    author = author.slice(0, half).trim();
  }
  if (!author || /unknown/i.test(author)) return 'Wikimedia Commons';
  // Some Commons authors are a web address ("http://www.president.gov.ua/", Dec 2026): show the site.
  const site = author.match(/^(?:https?:\/\/|www\.)(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?:[/?#]\S*)?$/i);
  if (site) author = site[1].toLowerCase();
  return author.length > 70 ? `${author.slice(0, 69).replace(/[\s,;]+\S*$/, '')}…` : author;
}

// The same name, short enough for the small print on a card. The post's text gives it in full.
export function cleanAuthor(raw: string): string {
  const author = authorName(raw);
  return author.length > 24 ? `${author.slice(0, 23)}…` : author;
}

// The original address of a loaded photo, unwrapping image proxies (?url=...) and without the visit counters
// Wikimedia adds (?utm_source=...), so the same picture fetched two ways still counts as the same picture.
export function photoKey(src: string): string {
  let address = src;
  try {
    address = new URL(src).searchParams.get('url') || src;
  } catch {
    // A key already: no web address in front.
  }
  return address.replace(/^https?:\/\//, '').replace(/[?&]utm_[^#]*/, '').toLowerCase();
}

// `credit` goes on the card, `fullCredit` (the whole name) into the render report and the post's text.
export type PhotoPick = { image: HTMLImageElement; title: string; credit: string; fullCredit: string; url: string; graphic?: boolean };

// GreaterNews is a commercial page that crops and overlays photos, so NonCommercial (NC) and
// NoDerivatives (ND) licences are out — a CC BY-NC-ND World Bank photo reached a Dec 2026 video.
export function usableLicense(license: string) {
  return !/\b(NC|ND)\b|non-?commercial|no-?deriv/i.test(license ?? '');
}

// The name alone: "Adama Barrow (current Gambian president) portrait" finds nothing, because a photo's title must have
// every word that was searched for.
export function plainSubject(query: string): string {
  return query
    .replace(/\([^)]*\)/g, ' ')
    .split(',')[0]
    .replace(/\b(portrait|headshot|photo|picture|performing|speaking|in action|football team|city skyline|skyline)\b/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

// A logo, flag, coat of arms or map instead of a photo: Commons keeps those as .svg, or names them so. They come
// after every real photo (Dec 2026: 8 of 181 cards showed only one of these).
export function isGraphic(url: string): boolean {
  let name = url.split(/[?#]/)[0].split('/').pop() ?? '';
  try {
    name = decodeURIComponent(name);
  } catch {
    // A stray % in the name: read it as it is.
  }
  name = name.replace(/_/g, ' ');
  return /\.svg$/i.test(name) || /\b(logo|wordmark|emblem|coat of arms|map|locator)\d*\b/i.test(name) || /^flag of .*\.(png|gif)$/i.test(name);
}

// The same for a loaded picture, where the name doesn't always say it ("Ghana_Police.png" is the police crest).
export function isDrawing(pick: PhotoPick): boolean {
  return pick.graphic ?? isGraphic(pick.url);
}

async function bestLicensedPhoto(query: string, exclude?: Set<string>): Promise<PhotoPick | null> {
  // No human reviews these before they're scheduled, so be strict: only the lead image of the
  // article the query names, then keyword matches that are demonstrably OF the query.
  const [wiki, commons, openverse] = await Promise.allSettled([
    searchWikipediaImages(query, { topOnly: true }),
    searchCommons(query),
    searchOpenverse(query),
  ]);
  const ok = (result: PromiseSettledResult<ImageResult[]>) => (result.status === 'fulfilled' ? result.value : []);
  const keyword = [...ok(commons), ...ok(openverse)].filter((result) => titleMatchesQuery(result.title, query));
  const usable = dedupeResults([...ok(wiki), ...keyword])
    .filter((result) => !exclude?.has(photoKey(result.fullUrl)))
    .filter((result) => usableLicense(result.license));
  const licensed = [...usable.filter((result) => !isGraphic(result.fullUrl)), ...usable.filter((result) => isGraphic(result.fullUrl))];
  let drawing: PhotoPick | null = null;
  for (const candidate of licensed.slice(0, 5)) {
    if (drawing && isGraphic(candidate.fullUrl)) break; // only more logos and maps from here on
    try {
      const image = await loadImageWithProxyFallback(candidate.fullUrl);
      const pick: PhotoPick = {
        image,
        title: candidate.title,
        credit: `Photo: ${cleanAuthor(candidate.author)} (${candidate.license})`,
        fullCredit: `Photo: ${authorName(candidate.author)} (${candidate.license})`,
        url: candidate.fullUrl,
        graphic: isGraphic(candidate.fullUrl) || looksDrawn(image, candidate.fullUrl),
      };
      if (!pick.graphic) return pick;
      drawing ??= pick;
    } catch {
      // Try the next candidate.
    }
  }
  return drawing;
}

// Broad web tier (Serper / Google Images) — far better relevance, but rights aren't guaranteed.
async function bestWebPhoto(query: string, exclude?: Set<string>): Promise<PhotoPick | null> {
  try {
    const broad = dedupeResults(await searchSerperImages(query)).filter(
      (result) => !LOOKALIKE_MARKERS.test(result.title) && !exclude?.has(photoKey(result.fullUrl)),
    );
    for (const candidate of broad.slice(0, 5)) {
      try {
        const image = await loadImageWithProxyFallback(candidate.fullUrl);
        const credit = `Photo: via ${candidate.author || 'web'}`;
        return { image, title: candidate.title, credit, fullCredit: credit, url: candidate.fullUrl };
      } catch {
        // Try the next candidate.
      }
    }
  } catch {
    // Serper unavailable (no key) or failed.
  }
  return null;
}

// Best photo for a query. Default prefers licensed sources then web (safest — used for auto-posting
// in the pipeline). `broadFirst` prefers Google Images relevance then licensed — for the studio,
// where a human reviews and swaps before exporting. `licensedOnly` never looks on the web.
// `exclude` holds photoKey()s already used (e.g. by earlier beats of the same video) to skip.
export async function findBestPhoto(
  query: string,
  opts: { broadFirst?: boolean; licensedOnly?: boolean; exclude?: Set<string> } = {},
): Promise<PhotoPick | null> {
  if (opts.licensedOnly) return bestLicensedPhoto(query, opts.exclude);
  if (opts.broadFirst) {
    return (await bestWebPhoto(query, opts.exclude)) ?? (await bestLicensedPhoto(query, opts.exclude));
  }
  return (await bestLicensedPhoto(query, opts.exclude)) ?? (await bestWebPhoto(query, opts.exclude));
}
