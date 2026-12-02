import { slides } from "./contant";

// The auth pages paint a large illustration (the first slide) that is the
// largest contentful paint. It is only requested once the login/register
// chunk has loaded, behind /api/deployment-info/. Hinting it at boot starts the
// download in parallel. index.html is shared by every route, so the hint is
// added from here and only on these two paths: in-app routes never fetch it.
const AUTH_HERO_PATHS = new Set(["/auth/jwt/login", "/auth/jwt/register"]);

const normalizePath = (pathname) =>
  typeof pathname === "string" && pathname.length > 1
    ? pathname.replace(/\/+$/, "")
    : pathname;

export const isAuthHeroPath = (pathname) =>
  AUTH_HERO_PATHS.has(normalizePath(pathname));

// The exact URL the first slide renders (Slider.jsx), by theme. index.html sets
// body[data-theme] before first paint, the same value ThemeProvider starts from.
export const authHeroUrl = (doc = document) => {
  const [first] = slides;
  const dark = doc.body?.getAttribute("data-theme") === "dark";
  return dark && first.darkImageUrl ? first.darkImageUrl : first.imageUrl;
};

export function preloadAuthHero(
  pathname = window.location.pathname,
  doc = document,
) {
  try {
    if (!isAuthHeroPath(pathname)) return null;
    const href = authHeroUrl(doc);
    const existing = [...doc.head.querySelectorAll('link[rel="preload"]')].find(
      (link) => link.getAttribute("href") === href,
    );
    if (existing) return existing;
    const link = doc.createElement("link");
    link.rel = "preload";
    link.as = "image";
    link.href = href;
    link.setAttribute("fetchpriority", "high");
    doc.head.appendChild(link);
    return link;
  } catch {
    return null;
  }
}
