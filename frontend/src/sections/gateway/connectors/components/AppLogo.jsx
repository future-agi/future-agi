import React from "react";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";

import { LogoMark } from "../../components/frame";
import { LIGHT_TILE_LOGOS, resolveAppLogo } from "../app-logo-resolver";

function appLogoSrc(app, mode) {
  return resolveAppLogo(app, mode).src;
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
