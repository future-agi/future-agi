import { paths } from "src/routes/paths";
import { isSameOriginPath } from "src/auth/same-origin-path";

export const generateNameFromEmail = (email) => {
  if (!email) return "";
  return email
    .split("@")[0]
    .replace(/[._-]+/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase())
    .trim();
};

// Org setup ends with a full page load. A return address that would leave
// this site is dropped for the default landing.
export const redirectAfterOrgSetup = (
  destination,
  fallback = paths.dashboard.root,
) => {
  window.location.href = isSameOriginPath(destination) ? destination : fallback;
};
