// The two values a release sets for the Studio tab. Runtime config
// (window.__FUTURE_AGI_CONFIG__, written by frontend/docker-entrypoint.sh)
// wins over the build-time value, as in ../shell/flags.js and
// src/config-global.js.
//
// VITE_OMEGA_CLI_PACKAGE: the published npm package that installs the Omega CLI
//   and its `omega dev`. When unset/empty, Studio shows a "Get the Omega CLI"
//   block linking to the public CLI installation docs (GitHub Releases /
//   Homebrew / source build) instead of an unpublished npm command. Invalid
//   overrides are rejected and hide the install step without leaking shell text.
// VITE_OMEGA_STUDIO_DOCS_URL: the public Studio guide. Defaults to
//   `https://docs.futureagi.com/docs/omega/components/studio` when unset.
//   Invalid/non-https overrides are rejected.

export const CLI_PACKAGE_KEY = "VITE_OMEGA_CLI_PACKAGE";
export const STUDIO_DOCS_URL_KEY = "VITE_OMEGA_STUDIO_DOCS_URL";
export const DEFAULT_CLI_INSTALL_DOCS_URL =
  "https://docs.futureagi.com/docs/omega/get-started/installation";
export const DEFAULT_STUDIO_DOCS_URL =
  "https://docs.futureagi.com/docs/omega/components/studio";

// An npm package name, scoped or not, with an optional exact version or
// dist-tag. Nothing else (spaces, shell characters, a URL, a path, a git
// spec) can reach the copyable command.
const NPM_NAME = /^(?:@[a-z0-9][a-z0-9._-]*\/)?[a-z0-9][a-z0-9._-]*$/;
const NPM_VERSION = /^[A-Za-z0-9][A-Za-z0-9.+_-]*$/;
const MAX_NAME_LENGTH = 214;

export function readReleaseValue(name, runtimeConfig, buildEnv) {
  const runtimeValue = runtimeConfig?.[name];
  const raw =
    runtimeValue !== undefined && runtimeValue !== null && runtimeValue !== ""
      ? runtimeValue
      : buildEnv?.[name];
  return typeof raw === "string" ? raw.trim() : "";
}

function releaseValue(name) {
  const runtimeConfig =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  let buildEnv = {};
  try {
    buildEnv = import.meta.env || {};
  } catch {
    buildEnv = {};
  }
  return readReleaseValue(name, runtimeConfig, buildEnv);
}

function resolveStudioDocsInput() {
  const raw = releaseValue(STUDIO_DOCS_URL_KEY);
  return raw === "" ? DEFAULT_STUDIO_DOCS_URL : raw;
}

/** `name` or `name@version` when the value is a plain npm package spec, else null. */
export function cliPackageSpec(value) {
  if (typeof value !== "string" || value === "") return null;
  const at = value.lastIndexOf("@");
  const [name, version] =
    at > 0 ? [value.slice(0, at), value.slice(at + 1)] : [value, null];
  if (name.length > MAX_NAME_LENGTH || !NPM_NAME.test(name)) return null;
  if (version !== null && !NPM_VERSION.test(version)) return null;
  return value;
}

/**
 * Classifies `VITE_OMEGA_CLI_PACKAGE` as:
 * - `"empty"` when unset/blank (show the "Get the Omega CLI" docs fallback)
 * - `"valid"` when set to a safe npm package spec (show `npm install -g <pkg>`)
 * - `"invalid"` when set to a malformed/unsafe string (hide the step completely)
 */
export function cliPackageState(...args) {
  const value = args.length > 0 ? args[0] : releaseValue(CLI_PACKAGE_KEY);
  if (value === undefined || value === null || (typeof value === "string" && value.trim() === "")) {
    return "empty";
  }
  return cliPackageSpec(typeof value === "string" ? value.trim() : value)
    ? "valid"
    : "invalid";
}

/** `npm install -g <package>` only when `VITE_OMEGA_CLI_PACKAGE` names a valid package, else null. */
export function cliInstallCommand(...args) {
  const value = args.length > 0 ? args[0] : releaseValue(CLI_PACKAGE_KEY);
  const spec = cliPackageSpec(value);
  return spec ? `npm install -g ${spec}` : null;
}

/** `npx <package> dev` only when `VITE_OMEGA_CLI_PACKAGE` names a valid package, else null. */
export function cliNpxDevCommand(...args) {
  const value = args.length > 0 ? args[0] : releaseValue(CLI_PACKAGE_KEY);
  const spec = cliPackageSpec(value);
  return spec ? `npx ${spec} dev` : null;
}

/** Public installation docs URL used when no npm CLI package is configured. */
export function cliInstallDocsUrl() {
  return DEFAULT_CLI_INSTALL_DOCS_URL;
}

/** The Studio guide URL (https only), defaulting to the public Studio guide when unset. */
export function studioDocsUrl(...args) {
  const value = args.length > 0 ? args[0] : resolveStudioDocsInput();
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    return url.toString();
  } catch {
    return null;
  }
}
