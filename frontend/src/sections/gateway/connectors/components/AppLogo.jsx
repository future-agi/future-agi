import React from "react";
import PropTypes from "prop-types";
import { alpha, useTheme } from "@mui/material/styles";

import { hashColor, tagBg } from "src/components/traceDetail/tagUtils";

import { LogoMark } from "../../components/frame";
import { APP_LOGOS } from "../app-logos.generated";

const CATEGORY_TONES = {
  developer: "primary",
  ai: "primary",
  communication: "info",
  data: "info",
  analytics: "info",
  productivity: "success",
  scheduling: "success",
  finance: "warning",
  marketing: "warning",
  crm: "warning",
  security: "error",
  research: "secondary",
  hr: "secondary",
};

// The initials tile: a soft tint of the category's colour with full-contrast
// letters. In dark mode the letters are white (the dark palette's `light`
// shades render dark, so tinted letters read about 1.5:1 on the tint); in
// light mode they take the colour's dark shade.
function categoryPalette(app, theme) {
  const isDark = theme.palette.mode === "dark";
  const category = app?.ee_category || app?.categories?.[0];
  const tone = category && CATEGORY_TONES[category];
  const paletteColor = tone ? theme.palette[tone] : null;
  if (paletteColor?.main) {
    return {
      tint: alpha(paletteColor.main, isDark ? 0.22 : 0.1),
      tintColor: isDark
        ? theme.palette.common.white
        : paletteColor.dark || paletteColor.main,
      tintBorder: alpha(paletteColor.main, isDark ? 0.4 : 0.24),
    };
  }
  const key = app?.id || app?.name || "";
  return {
    tint: key ? tagBg(hashColor(key), isDark) : undefined,
    tintColor: isDark ? theme.palette.common.white : undefined,
    tintBorder: undefined,
  };
}

// Logos drawn dark on their own white square (Notion's mark). Their dark
// variant fills the whole mark white, so on a dark page it reads as a blank
// tile; in dark mode they keep the light artwork on a white tile instead.
const LIGHT_TILE_LOGOS = new Set(["notion"]);

// Only bundled, root-relative assets are loaded from catalog icon fields.
function bundled(src) {
  return typeof src === "string" &&
    src.startsWith("/assets/") &&
    !src.includes("\\")
    ? src
    : null;
}

// Tail-catalog brand favicon fallback from a verified vendor domain when no
// bundled SVG exists. LogoMark falls back to crisp initials cleanly on error.
function vendorFavicon(app) {
  const domains = app?.vendor?.domains;
  if (!Array.isArray(domains) || domains.length === 0) return null;
  const raw = String(domains[0] || "")
    .trim()
    .toLowerCase()
    .replace(/^https?:\/\//, "")
    .split("/")[0];
  if (
    !raw ||
    !raw.includes(".") ||
    raw.endsWith(".test") ||
    raw.endsWith(".local") ||
    raw.endsWith(".invalid") ||
    !/^[a-z0-9.-]+$/.test(raw)
  ) {
    return null;
  }
  return `https://www.google.com/s2/favicons?domain=${encodeURIComponent(raw)}&sz=64`;
}

// The app's mark: the console's own logo for its catalog id (APP_LOGOS, its
// dark variant in dark mode when there is one), else the catalog's icon when
// that is a bundled asset, else a verified vendor-domain brand favicon, else
// none (LogoMark then shows the initials).
function appLogoSrc(app, mode) {
  const own =
    typeof app?.id === "string" && Object.hasOwn(APP_LOGOS, app.id)
      ? APP_LOGOS[app.id]
      : null;
  const darkArtwork = mode === "dark" && !LIGHT_TILE_LOGOS.has(app?.id);
  const ownSrc =
    own && bundled(darkArtwork ? own.dark || own.light : own.light);
  if (ownSrc) return ownSrc;
  const icon = app?.icon;
  const catalogBundled = bundled(
    icon && (mode === "dark" ? icon.dark : icon.light),
  );
  if (catalogBundled) return catalogBundled;
  return vendorFavicon(app);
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
  const { tint, tintColor, tintBorder } = categoryPalette(app, theme);
  const lightTile = mode === "dark" && LIGHT_TILE_LOGOS.has(app?.id);
  return (
    <LogoMark
      name={app?.name}
      initials={appInitials(app?.name)}
      tint={tint}
      tintColor={tintColor}
      tintBorder={tintBorder}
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
