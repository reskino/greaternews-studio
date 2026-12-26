import { afterEach, describe, expect, it, vi } from 'vitest';
import { wikimedia } from '../imageSearch';

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const busy = () => reply({ error: { code: 'cirrussearch-too-busy-error', info: 'Search is currently too busy.' } });
const answers = (...replies: Array<() => Response>) => {
  const fetch = vi.fn(async () => (replies.length > 1 ? replies.shift()! : replies[0])());
  vi.stubGlobal('fetch', fetch);
  return fetch;
};

afterEach(() => vi.unstubAllGlobals());

describe('Wikimedia searches', () => {
  it('asks again when the search is busy, instead of finding nothing', async () => {
    const fetch = answers(busy, () => reply({}, 503), () => reply({ query: { pages: { 1: {} } } }));
    expect(await wikimedia('https://commons.example', 3, 1)).toEqual({ query: { pages: { 1: {} } } });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it('says so when it stays busy, and never repeats a refused request', async () => {
    answers(busy);
    await expect(wikimedia('https://commons.example', 2, 1)).rejects.toThrow('too-busy');
    const fetch = answers(() => reply({}, 403));
    await expect(wikimedia('https://commons.example', 3, 1)).rejects.toThrow('HTTP 403');
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
