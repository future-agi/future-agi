import React from "react";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";

import { LogoMark } from "../../components/frame";
import { APP_LOGOS } from "../app-logos.generated";

// Logos drawn dark on their own white square (Notion's mark). Their dark
// variant fills the whole mark white, so on a dark page it reads as a blank
// tile; in dark mode they keep the light artwork on a white tile instead.
const LIGHT_TILE_LOGOS = new Set(["notion"]);

// Multi-product vendor suites whose sibling apps share a bundled brand mark.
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

function ownLogoEntry(app) {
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

// The app's mark: the console's own bundled logo for its catalog id (or twin/
// suite slug), else the catalog's bundled asset or validated inline SVG icon,
// else none (LogoMark then shows high-contrast Inter initials).
function appLogoSrc(app, mode) {
  const matched = ownLogoEntry(app);
  if (matched) {
    const darkArtwork = mode === "dark" && !LIGHT_TILE_LOGOS.has(matched.key);
    const ownSrc = bundled(
      darkArtwork
        ? matched.entry.dark || matched.entry.light
        : matched.entry.light,
    );
    if (ownSrc) return ownSrc;
  }
  const icon = app?.icon;
  if (icon && typeof icon === "object") {
    const candidate =
      mode === "dark" ? icon.dark || icon.light : icon.light || icon.dark;
    const catalogBundled = bundled(candidate);
    if (catalogBundled) return catalogBundled;
    const inlineUri = inlineSvgDataUri(candidate);
    if (inlineUri) return inlineUri;
  }
  return null;
}

// The initials of an app with no logo, chosen to tell apart apps whose names
// start alike (Mailgun and Mailjet were both "MA"): a name of two words or of
// CamelCase parts takes the first letter of the first two (MailerLite ML); a
// one-word name takes its first letter and the consonant that opens its
// second syllable (Mailgun MG, Mailjet MJ, Shopify SP), else its first two.
const VOWELS = "aeiouy";
function appInitials(name) {
  const words = String(name || "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .split(/[^a-zA-Z0-9]+/)
    .filter(Boolean);
  if (words.length === 0) return "?";
  if (words.length > 1) return (words[0][0] + words[1][0]).toUpperCase();
  const word = words[0].toLowerCase();
  let start = 1;
  while (start < word.length && !VOWELS.includes(word[start])) start += 1;
  while (start < word.length && VOWELS.includes(word[start])) start += 1;
  let end = start;
  while (end < word.length && !VOWELS.includes(word[end])) end += 1;
  if (end === start) return word.slice(0, 2).toUpperCase();
  // The last consonant before the next vowel opens the second syllable; a
  // run of consonants at the end gives its first.
  const second = end < word.length ? word[end - 1] : word[start];
  return (word[0] + second).toUpperCase();
}

export default function AppLogo({ app, size = 32 }) {
  const theme = useTheme();
  const mode = theme.palette.mode;
  const lightTile = mode === "dark" && LIGHT_TILE_LOGOS.has(app?.id);
  return (
    <LogoMark
      name={app?.name}
      initials={appInitials(app?.name)}
      src={appLogoSrc(app, mode)}
      surface={lightTile ? "common.white" : undefined}
      size={size}
      framed
    />
  );
}

AppLogo.propTypes = {
  app: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    ee_category: PropTypes.string,
    categories: PropTypes.arrayOf(PropTypes.string),
    icon: PropTypes.shape({ light: PropTypes.string, dark: PropTypes.string }),
    vendor: PropTypes.shape({ domains: PropTypes.arrayOf(PropTypes.string) }),
  }).isRequired,
  size: PropTypes.number,
};
