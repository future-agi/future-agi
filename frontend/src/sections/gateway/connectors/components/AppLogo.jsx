import React from "react";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";

import { LogoMark } from "../../components/frame";
import { LIGHT_TILE_LOGOS, resolveAppLogo } from "../app-logo-resolver";

function appLogoSrc(app, mode) {
  return resolveAppLogo(app, mode).src;
}

const VOWELS = /[aeiouy]/i;
function appInitials(name) {
  const words = (name || "")
    .trim()
    .split(/[^a-zA-Z0-9]+/)
    .filter(Boolean);
  if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
  const word = words[0];
  if (!word) return "?";
  if (word.length === 1) return word.toUpperCase();
  const camel = word.slice(1).match(/[A-Z]/);
  if (camel) return (word[0] + camel[0]).toUpperCase();
  let i = 0;
  while (i < word.length && !VOWELS.test(word[i])) i += 1;
  while (i < word.length && VOWELS.test(word[i])) i += 1;
  const start = i;
  while (i < word.length && !VOWELS.test(word[i])) i += 1;
  const end = i;
  if (start === word.length) return word.slice(0, 2).toUpperCase();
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
