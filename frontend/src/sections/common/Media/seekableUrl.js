// A media URL a player can seek in exactly.
//
// A server that answers a media request with `200` and no `Accept-Ranges`
// makes the element unseekable (`seekable` = 0–0): setting `currentTime`
// snaps back to 0. The prototype's mock WAV endpoint is one; so are some
// signed-URL proxies. Lenses and call views need exact seeks (turns, Align
// on turns, drift correction), so they play a Blob URL of the file instead:
// shared by every active player and bounded by an LRU cache that revokes idle
// Blob URLs once evicted.
import { useEffect, useMemo, useState } from "react";
import { blobUrlManager } from "src/utils/memory-management";

export const MAX_SEEKABLE_URL_CACHE_SIZE = 24;

// url -> { promise: Promise<string>, blobUrl: string | null, refs: number, pending: boolean }
const cache = new Map();

const isLocal = (url) => /^(blob:|data:)/i.test(String(url ?? ""));

function touchEntry(url, entry) {
  cache.delete(url);
  cache.set(url, entry);
}

function revokeEntry(entry) {
  if (!entry.blobUrl) return;
  const blobUrl = entry.blobUrl;
  entry.blobUrl = null;
  blobUrlManager.revokeBlobUrl(blobUrl);
}

function evictIdleEntries(
  protectedUrl = null,
  maxEntries = MAX_SEEKABLE_URL_CACHE_SIZE,
) {
  if (cache.size <= maxEntries) return;
  for (const [key, entry] of cache.entries()) {
    if (cache.size <= maxEntries) break;
    if (key === protectedUrl || entry.refs > 0 || entry.pending) continue;
    cache.delete(key);
    revokeEntry(entry);
  }
}

function getOrCreateEntry(url) {
  const existing = cache.get(url);
  if (existing) {
    touchEntry(url, existing);
    return existing;
  }
  const entry = {
    promise: null,
    blobUrl: null,
    refs: 0,
    pending: true,
  };
  entry.promise = fetch(url)
    .then((res) => {
      if (!res.ok) throw new Error(`${res.status}`);
      return res.blob();
    })
    .then((blob) => {
      entry.pending = false;
      if (cache.get(url) !== entry) {
        return null;
      }
      const blobUrl = blobUrlManager.createBlobUrl(blob);
      entry.blobUrl = blobUrl;
      evictIdleEntries(url);
      return blobUrl;
    })
    .catch((err) => {
      entry.pending = false;
      if (cache.get(url) === entry) {
        cache.delete(url);
      }
      throw err;
    });
  cache.set(url, entry);
  evictIdleEntries(url);
  return entry;
}

function retainSeekableUrl(url) {
  if (!url || isLocal(url)) {
    return { promise: Promise.resolve(url ?? null), release: () => {} };
  }
  const entry = getOrCreateEntry(url);
  entry.refs += 1;
  let released = false;
  return {
    promise: entry.promise,
    release: () => {
      if (released) return;
      released = true;
      entry.refs = Math.max(0, entry.refs - 1);
      evictIdleEntries();
    },
  };
}

/** Resolve a URL to a Blob URL (LRU-cached); local URLs pass through. */
export function seekableUrl(url) {
  if (!url || isLocal(url)) return Promise.resolve(url ?? null);
  return getOrCreateEntry(url).promise;
}

/** Revoke all settled Blob URLs and clear the cache (for cleanup/tests). */
export function clearSeekableUrlCache() {
  for (const entry of cache.values()) {
    revokeEntry(entry);
  }
  cache.clear();
}

/**
 * @param {(string|null|undefined)[]} urls
 * @returns {{urls: (string|null)[], ready: boolean, error: boolean}}
 *   `urls` holds the seekable URL per input once resolved (null until then,
 *   and null for a missing input)
 */
export function useSeekableUrls(urls) {
  const key = (urls ?? []).map((u) => u ?? "").join("|");
  const list = useMemo(() => (urls ?? []).map((u) => u ?? null), [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const [state, setState] = useState({ key: null, urls: [], error: false });
  useEffect(() => {
    let alive = true;
    const retained = list.map((u) => retainSeekableUrl(u));
    Promise.all(retained.map((item) => item.promise))
      .then((resolved) => {
        if (alive) {
          setState({ key, urls: resolved, error: false });
        } else {
          evictIdleEntries();
        }
      })
      .catch(() => {
        // Fall back to the original URLs: they still play from the start.
        if (alive) setState({ key, urls: list, error: true });
      });
    return () => {
      alive = false;
      retained.forEach((item) => item.release());
    };
  }, [key, list]);
  const ready = state.key === key;
  return {
    urls: ready ? state.urls : list.map(() => null),
    ready,
    error: ready && state.error,
  };
}

export default useSeekableUrls;
