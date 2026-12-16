import type { APIRequestContext, Request } from '@playwright/test';

type Headers = Record<string, string>;

// First hop only: Playwright owns redirects and may forward this nonsecret header.
// A different port (notably OTLP) is a different pool. Never set a browser default.
export function firstHopOptions<T extends { headers?: Headers }>(target: string | Request, backendURL: string,
  options: T, baseURL?: string) {
  const url = URL.parse(typeof target === 'string' ? target : target.url(), baseURL);
  if (!url || url.protocol !== 'http:' || !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
    || url.origin !== new URL(backendURL).origin) return options;
  // Match Playwright's fetch(Request) precedence, then own Connection regardless of spelling.
  const original = options.headers ?? (typeof target === 'string' ? {} : target.headers());
  const headers = Object.fromEntries(Object.entries(original).filter(([name]) => name.toLowerCase() !== 'connection'));
  return { ...options, headers: { ...headers, Connection: 'close' } };
}

// Playwright dials ::1 first and waits 300 ms per address; the stack publishes IPv4 ports.
// Only the dialled URL changes: E2E.apiUrl stays the origin flows match browser traffic against.
export function ipv4Loopback(target: string, backendURL: string, baseURL?: string): string {
  const url = URL.parse(target, baseURL);
  if (!url || url.protocol !== 'http:' || url.hostname !== 'localhost' || url.origin !== new URL(backendURL).origin) return target;
  url.hostname = '127.0.0.1';
  return url.href;
}

// A view over one public request context, not a new jar, retry layer or disposal owner.
export function backendRequestContext(req: APIRequestContext, backendURL: string, baseURL?: string): APIRequestContext {
  const options = (url: string | Request, opts: Parameters<APIRequestContext['fetch']>[1] = {}) =>
    firstHopOptions(url, backendURL, opts, baseURL);
  const target = <T extends string | Request>(url: T) =>
    typeof url === 'string' ? ipv4Loopback(url, backendURL, baseURL) : url;
  return {
    get: (url, opts) => req.get(target(url), options(url, opts)),
    head: (url, opts) => req.head(target(url), options(url, opts)),
    post: (url, opts) => req.post(target(url), options(url, opts)),
    put: (url, opts) => req.put(target(url), options(url, opts)),
    patch: (url, opts) => req.patch(target(url), options(url, opts)),
    delete: (url, opts) => req.delete(target(url), options(url, opts)),
    fetch: (url, opts) => req.fetch(target(url), options(url, opts)),
    storageState: opts => req.storageState(opts),
    dispose: opts => req.dispose(opts),
    [Symbol.asyncDispose]: () => req[Symbol.asyncDispose](),
    tracing: req.tracing,
  };
}
