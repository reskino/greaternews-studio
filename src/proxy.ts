// The studio's own Cloudflare Worker (cloudflare-worker/tts-proxy.js): voices, script drafts and web
// photo search, with every key kept on the worker. When the worker has a STUDIO_PASSCODE set, each
// device is asked for it once.
export const PROXY = import.meta.env.VITE_TTS_PROXY_URL;
const PASS_KEY = 'gn-studio-passcode';

/** The worker's address for one of its jobs ("beats", "images"). */
export function proxyUrl(mode: string, params: Record<string, string>): string {
  const query = new URLSearchParams({ mode, ...params });
  return `${PROXY}${PROXY?.includes('?') ? '&' : '?'}${query}`;
}

function remembered(): string {
  try {
    return window.localStorage.getItem(PASS_KEY) ?? '';
  } catch {
    return '';
  }
}

function remember(pass: string) {
  try {
    if (pass) window.localStorage.setItem(PASS_KEY, pass);
    else window.localStorage.removeItem(PASS_KEY);
  } catch {
    // Private browsing: it is asked for again next time.
  }
}

let asking: Promise<string> | null = null; // several requests at once ask only once

function askPasscode(): Promise<string> {
  asking ??= Promise.resolve(window.prompt('This studio is locked. Enter the GreaterNews passcode:')?.trim() ?? '');
  const answer = asking;
  void answer.then(() => window.setTimeout(() => { asking = null; }, 0));
  return answer;
}

export async function proxyFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const send = (pass: string) => fetch(url, pass ? { ...init, headers: { 'X-Studio-Pass': pass } } : init);
  const response = await send(remembered());
  if (response.status !== 401) return response;
  const pass = await askPasscode();
  if (!pass) return response;
  remember(pass); // before the retry: its time limit may have run out while the passcode was typed
  const retry = await send(pass);
  if (retry.status === 401) remember('');
  return retry;
}
