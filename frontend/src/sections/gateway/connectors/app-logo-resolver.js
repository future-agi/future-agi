import { APP_LOGOS } from "./app-logos.generated";

// Logos drawn dark on their own white square (Notion's mark). Their dark
// variant fills the whole mark white, so on a dark page it reads as a blank
// tile; in dark mode they keep the light artwork on a white tile instead.
export const LIGHT_TILE_LOGOS = new Set(["notion"]);

// Multi-product vendor suites whose sibling apps share a bundled brand mark.
export const SUITE_PREFIXES = new Set([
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

// Only bundled, root-relative assets are loaded from path-based catalog icons.
function bundled(src) {
  return typeof src === "string" &&
    src.startsWith("/assets/") &&
    !src.includes("\\")
    ? src
    : null;
}

// Backend catalog icons (`connector_catalog._icon_card`) are validated plain
// inline SVGs. Render them safely as data URIs in <img> (browsers never run
// scripts or fetch external resources inside <img src="data:image/svg+xml">),
// while still rejecting any unsafe tags/handlers or remote URLs.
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

function productLogoEntry(app) {
  const id = typeof app?.id === "string" ? app.id.trim().toLowerCase() : "";
  if (id && Object.hasOwn(APP_LOGOS, id)) {
    return { key: id, entry: APP_LOGOS[id] };
  }
  if (id) {
    const stripped = id.replace(
      /-(?:remote-mcp|mcp-server|mcp|cloud|api)$/,
      "",
    );
    if (stripped && stripped !== id && Object.hasOwn(APP_LOGOS, stripped)) {
      return { key: stripped, entry: APP_LOGOS[stripped] };
    }
  }
  return null;
}

function suiteLogoEntry(app) {
  const id = typeof app?.id === "string" ? app.id.trim().toLowerCase() : "";
  if (id) {
    const prefix = id.split("-")[0];
    if (
      prefix &&
      prefix !== id &&
      SUITE_PREFIXES.has(prefix) &&
      Object.hasOwn(APP_LOGOS, prefix)
    ) {
      return { key: prefix, entry: APP_LOGOS[prefix] };
    }
  }
  const group =
    typeof app?.group === "string" ? app.group.trim().toLowerCase() : "";
  if (group && Object.hasOwn(APP_LOGOS, group)) {
    return { key: group, entry: APP_LOGOS[group] };
  }
  return null;
}

function bundledEntrySrc(matched, mode) {
  if (!matched) return null;
  const darkArtwork = mode === "dark" && !LIGHT_TILE_LOGOS.has(matched.key);
  return bundled(
    darkArtwork
      ? matched.entry.dark || matched.entry.light
      : matched.entry.light,
  );
}

// Resolve an app's mark with explicit source classification so the UI and
// coverage reports share one source of truth:
//  1. Product-specific bundled asset (exact id or twin-stripped slug)
//  2. Catalog per-product icon (bundled asset or validated inline SVG) —
//     checked BEFORE falling back to a shared parent suite mark
//  3. Shared vendor suite / group parent mark
//  4. Initials fallback (LogoMark renders high-contrast Inter initials)
export function resolveAppLogo(app, mode = "light") {
  const productMatch = productLogoEntry(app);
  const productSrc = bundledEntrySrc(productMatch, mode);
  if (productSrc) {
    return { src: productSrc, source: "product", key: productMatch.key };
  }
  const icon = app?.icon;
  if (icon && typeof icon === "object") {
    const candidate =
      mode === "dark" ? icon.dark || icon.light : icon.light || icon.dark;
    const catalogBundled = bundled(candidate);
    if (catalogBundled) {
      return {
        src: catalogBundled,
        source: "catalog_icon",
        key: app?.id || "",
      };
    }
    const inlineUri = inlineSvgDataUri(candidate);
    if (inlineUri) {
      return { src: inlineUri, source: "catalog_icon", key: app?.id || "" };
    }
  }
  const suiteMatch = suiteLogoEntry(app);
  const suiteSrc = bundledEntrySrc(suiteMatch, mode);
  if (suiteSrc) {
    return { src: suiteSrc, source: "suite", key: suiteMatch.key };
  }
  return { src: null, source: "initials", key: "" };
}

export function computeLogoCoverage(apps = [], mode = "light") {
  const summary = {
    total: 0,
    product: 0,
    catalog_icon: 0,
    suite: 0,
    initials: 0,
    initials_share: 0,
    missing_ids: [],
  };
  for (const app of apps) {
    if (!app || typeof app !== "object") continue;
    summary.total += 1;
    const resolved = resolveAppLogo(app, mode);
    summary[resolved.source] += 1;
    if (resolved.source === "initials" && app.id) {
      summary.missing_ids.push(app.id);
    }
  }
  summary.initials_share =
    summary.total > 0
      ? Number((summary.initials / summary.total).toFixed(4))
      : 0;
  return summary;
}
