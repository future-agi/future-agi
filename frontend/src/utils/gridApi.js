/**
 * AG Grid keeps datasource callbacks alive after a React grid is replaced.
 * Calling an API from one of those callbacks can restart server-side loads or
 * retain destroyed grid state, so every asynchronous boundary must fail
 * closed once the owning grid has gone away.
 */
export function isGridApiLive(api) {
  if (!api) return false;

  try {
    return typeof api.isDestroyed !== "function" || api.isDestroyed() !== true;
  } catch {
    return false;
  }
}

/**
 * Returns `api` while its grid is mounted and not destroyed, otherwise null.
 * Use it to read the API again after every `await`: a grid can unmount (tab
 * switch, navigation) while a request is in flight, which clears a React ref
 * to null and destroys any API a provider still holds.
 */
export function getLiveGridApi(api) {
  return isGridApiLive(api) ? api : null;
}

export function withLiveGridApi(api, callback) {
  if (!isGridApiLive(api)) return false;
  callback(api);
  return true;
}
