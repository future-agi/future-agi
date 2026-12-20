import { HOST_API } from 'src/config-global';

const isLoopback = (hostname) => hostname === 'localhost' || hostname === '127.0.0.1';

/** Resolve the API base address (origin plus any path prefix, such as `/api`),
 * never the frontend's own root. A path-only value (`VITE_HOST_API=/api`, the
 * single-origin setup) resolves against the page origin, as the browser does.
 * Fail closed if the highest-precedence configured address is invalid instead
 * of falling back.
 */
export function publicApiOrigin() {
  const runtime = typeof window !== 'undefined' ? window.__FUTURE_AGI_CONFIG__ : undefined;
  const configured = runtime?.VITE_PUBLIC_API_ORIGIN || import.meta.env.VITE_PUBLIC_API_ORIGIN || HOST_API;
  try {
    const base = typeof configured === 'string' && configured.startsWith('/') && typeof window !== 'undefined' ? window.location.origin : undefined;
    const url = new URL(configured, base);
    const localDevelopment = url.protocol === 'http:' && isLoopback(url.hostname) && typeof window !== 'undefined' && isLoopback(window.location.hostname);
    if ((url.protocol !== 'https:' && !localDevelopment) || url.username || url.password || url.search || url.hash) {
      return { origin: null, error: 'not_https' };
    }
    return { origin: `${url.origin}${url.pathname.replace(/\/+$/, '')}`, error: null };
  } catch {
    return { origin: null, error: 'not_https' };
  }
}
