import { APP_LOGOS } from "./app-logos.generated.js";

// Logos drawn dark on their own white square (Notion's mark). Their dark
// variant fills the whole mark white, so on a dark page it reads as a blank
// tile; in dark mode they keep the light artwork on a white tile instead.
export const LIGHT_TILE_LOGOS = new Set(["notion"]);

// Multi-product vendor suites whose sibling apps may fall back to a bundled
// parent mark only when neither a product-specific mark nor a catalog icon
// exists.
const SUITE_PREFIXES = new Set([
  "adobe",
  "atlassian",
  "aws",
  "azure",
  "cloudflare",
  "google",
  "microsoft",
  "sap",
  "zoho",
]);

function bundled(src) {
  return typeof src === "string" &&
    src.startsWith("/assets/") &&
    !src.includes("\\")
    ? src
    : null;
}

function inlineSvgDataUri(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^<svg\b[\s\S]*<\/svg>$/i.test(trimmed)) return null;
  const withoutXmlns = trimmed.replace(
    /\bxmlns(?::xlink)?=["']https?:\/\/www\.w3\.org\/(?:2000\/svg|1999\/xlink)["']/gi,
    "",
  );
  if (
    /<(?:script|foreignObject|iframe|object|embed|link|meta|style)\b/i.test(
      withoutXmlns,
    ) ||
    /\bon[a-z]+\s*=/i.test(withoutXmlns) ||
    /javascript:|data:|https?:\/\//i.test(withoutXmlns)
  ) {
    return null;
  }
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(trimmed)}`;
}

function bundledEntrySrc(key, entry, mode) {
  if (!entry) return null;
  const darkArtwork = mode === "dark" && !LIGHT_TILE_LOGOS.has(key);
  return bundled(darkArtwork ? entry.dark || entry.light : entry.light);
}

function catalogIconSrc(app, mode) {
  const icon = app?.icon;
  if (!icon || typeof icon !== "object") return null;
  const candidate =
    mode === "dark" ? icon.dark || icon.light : icon.light || icon.dark;
  const catalogBundled = bundled(candidate);
  if (catalogBundled) return catalogBundled;
  return inlineSvgDataUri(candidate);
}

// Shared logo resolver used by AppLogo, coverage reports, and tests.
// Precedence: product-specific bundled mark -> product catalog icon ->
// suite parent fallback -> initials.
export function resolveAppLogo(app, mode = "light") {
  const id = typeof app?.id === "string" ? app.id.trim().toLowerCase() : "";
  if (id && Object.hasOwn(APP_LOGOS, id)) {
    const src = bundledEntrySrc(id, APP_LOGOS[id], mode);
    if (src) return { src, kind: "product", key: id };
  }
  if (id) {
    const stripped = id.replace(
      /-(?:remote-mcp|mcp-server|mcp|cloud|api)$/,
      "",
    );
    if (stripped && stripped !== id && Object.hasOwn(APP_LOGOS, stripped)) {
      const src = bundledEntrySrc(stripped, APP_LOGOS[stripped], mode);
      if (src) return { src, kind: "product", key: stripped };
    }
  }

  const iconSrc = catalogIconSrc(app, mode);
  if (iconSrc) {
    return { src: iconSrc, kind: "catalog_icon", key: id || null };
  }

  if (id) {
    const prefix = id.split("-")[0];
    if (
      prefix &&
      prefix !== id &&
      SUITE_PREFIXES.has(prefix) &&
      Object.hasOwn(APP_LOGOS, prefix)
    ) {
      const src = bundledEntrySrc(prefix, APP_LOGOS[prefix], mode);
      if (src) return { src, kind: "suite_parent", key: prefix };
    }
  }
  const group =
    typeof app?.group === "string" ? app.group.trim().toLowerCase() : "";
  if (group && Object.hasOwn(APP_LOGOS, group)) {
    const src = bundledEntrySrc(group, APP_LOGOS[group], mode);
    if (src) return { src, kind: "suite_parent", key: group };
  }

  return { src: null, kind: "initials", key: null };
}
