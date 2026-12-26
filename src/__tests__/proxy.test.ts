import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
// @ts-expect-error the worker is plain JavaScript (it is pasted into Cloudflare as it is)
import worker from '../../cloudflare-worker/tts-proxy.js';

const SITE = 'https://reskino.github.io';
const env = { ALLOWED_ORIGIN: SITE, SERPER_API_KEY: 'secret-serper-key', GROQ_API_KEY: 'secret-groq-key' };
const ask = (query: string, headers: Record<string, string> = { Origin: SITE }, settings: Record<string, string> = env, method = 'GET') =>
  worker.fetch(new Request(`https://worker.example/?${query}`, { method, headers }), settings) as Promise<Response>;

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe('the worker answers only the studio', () => {
  it('refuses other sites and scripts without an origin', async () => {
    expect((await ask('text=hello&voice=groq', { Origin: 'https://evil.example' })).status).toBe(403);
    expect((await ask('text=hello&voice=groq', {})).status).toBe(403);
    expect((await ask('mode=images&q=accra', {})).status).toBe(403);
  });

  it('asks for the passcode when one is set', async () => {
    const locked = { ...env, STUDIO_PASSCODE: 'open sesame' };
    expect((await ask('mode=images&q=', { Origin: SITE }, locked)).status).toBe(401);
    expect((await ask('mode=images&q=', { Origin: SITE, 'X-Studio-Pass': 'wrong' }, locked)).status).toBe(401);
    expect((await ask('mode=images&q=', { Origin: SITE, 'X-Studio-Pass': 'open sesame' }, locked)).status).toBe(400); // let in: "missing q"
    expect((await ask('mode=images', { Origin: SITE }, locked, 'OPTIONS')).status).toBe(204);
  });

  it('searches photos with its own key and never shows it', async () => {
    const upstream = vi.fn(async (_url: string, init: RequestInit) => {
      expect((init.headers as Record<string, string>)['X-API-KEY']).toBe('secret-serper-key');
      return new Response(JSON.stringify({ images: [{ title: 'Accra', imageUrl: 'https://x/accra.jpg' }], searchParameters: {} }));
    });
    vi.stubGlobal('fetch', upstream);
    const response = await ask('mode=images&q=accra%20skyline');
    const body = await response.text();
    expect(response.status).toBe(200);
    expect(response.headers.get('Access-Control-Allow-Origin')).toBe(SITE);
    expect(JSON.parse(body).images).toHaveLength(1);
    expect(body).not.toContain('secret');
    expect((await ask('mode=images&q=accra', { Origin: SITE }, { ALLOWED_ORIGIN: SITE })).status).toBe(503);
  });
});

describe('the studio asks for the passcode once', () => {
  let store: Record<string, string>;
  const prompt = vi.fn((): string | null => 'open sesame');

  beforeEach(() => {
    store = {};
    prompt.mockClear();
    vi.stubGlobal('window', {
      prompt,
      setTimeout,
      localStorage: { getItem: (k: string) => store[k] ?? null, setItem: (k: string, v: string) => { store[k] = v; }, removeItem: (k: string) => { delete store[k]; } },
    });
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit = {}) =>
      new Response('', { status: (init.headers as Record<string, string> | undefined)?.['X-Studio-Pass'] === 'open sesame' ? 200 : 401 })));
  });

  it('remembers a passcode that works, even when several requests ask at once', async () => {
    const { proxyFetch } = await import('../proxy');
    const answers = await Promise.all([proxyFetch('https://w/1'), proxyFetch('https://w/2'), proxyFetch('https://w/3')]);
    expect(answers.map((r) => r.status)).toEqual([200, 200, 200]);
    expect(prompt).toHaveBeenCalledTimes(1);
    expect((await proxyFetch('https://w/4')).status).toBe(200);
    expect(prompt).toHaveBeenCalledTimes(1);
  });

  it('keeps the passcode when typing it outlasts the request', async () => {
    const { proxyFetch } = await import('../proxy');
    const answered = vi.fn(async (_url: string, init: RequestInit = {}) => {
      if (!(init.headers as Record<string, string> | undefined)?.['X-Studio-Pass']) return new Response('', { status: 401 });
      if (answered.mock.calls.length === 2) throw new DOMException('timed out', 'TimeoutError');
      return new Response('', { status: 200 });
    });
    vi.stubGlobal('fetch', answered);
    await expect(proxyFetch('https://worker.example/?mode=beats')).rejects.toThrow('timed out');
    expect((await proxyFetch('https://worker.example/?mode=beats')).status).toBe(200); // the next try just works
    expect(prompt).toHaveBeenCalledTimes(1);
  });

  it('forgets a wrong one and leaves an unlocked worker alone', async () => {
    const { proxyFetch } = await import('../proxy');
    prompt.mockReturnValueOnce('wrong');
    expect((await proxyFetch('https://w/1')).status).toBe(401);
    expect(store).toEqual({});
    prompt.mockReturnValueOnce(null);
    expect((await proxyFetch('https://w/2')).status).toBe(401);
  });
});
