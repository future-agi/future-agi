// Auth URLs can appear verbatim or inside next=/returnTo=. Keep routing and
// non-secret query values intact; replace only the credential value/segment.
// Include GCP Marketplace and the SOS handoff emitted by accounts, in addition
// to OAuth/SAML and AWS Marketplace. No real credential examples belong here.
export const AUTH_CREDENTIAL_PARAMS = Object.freeze([
  "sso_code",
  "sso_token",
  "access_token",
  "refresh_token",
  "onboarding_token",
  "onboarding_gcp_token",
  "access",
  "refresh",
  "challenge_token",
]);
export const REDACTED_AUTH_SECRET = "auth-secret-redacted";

// access= also names page settings, such as the model catalog's Access filter
// (access=managed, access=own_key). A legacy session link put a JWT there. A
// value that is one word of letters and underscores, at most 24 characters,
// is a setting and stays; any other value (digits, dots, hyphens, a percent
// escape, a longer word) is still a credential. Letters are written as
// [^\W\d] because the replay blocklist rewrites bare letters in the source.
const PLAIN_ACCESS_VALUE = "[^\\W\\d]{1,24}";
const ALWAYS_CREDENTIAL_PARAMS = AUTH_CREDENTIAL_PARAMS.filter(
  (param) => param !== "access",
);
// A sign-in redirect's one-time code (accounts handoff_exchange) is 43
// URL-safe base64 characters. The page's first script takes it out of the
// address, but the navigation timing entry and early breadcrumbs keep the URL
// the page opened with. Only a value of exactly that shape is a credential;
// code=python and an OAuth provider's own code= stay. Written as [\w-], not a
// letter range, for the same replay blocklist reason as above.
const HANDOFF_CODE_VALUE = "[\\w-]{43}";

const encoded = (value, depth) => {
  let result = value;
  for (let i = 0; i < depth; i += 1) result = encodeURIComponent(result);
  return result.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
};

// Bound inspection work, NOT the depth at which secrets are protected. A URL
// encoded past this budget contains a percent escape with eight `25` layers.
// Fail closed on that entire whitespace/quote-delimited token before applying
// the bounded layer-specific rules. Anchoring at token boundaries makes the
// lookahead scan each token once, not once for every possible suffix. This is
// also expressible as a plain rule for New Relic's string-only obfuscator.
const ENCODING_INSPECTION_BUDGET = 8;
const overBudget = new RegExp(
  `(^|[\\s"'<>])(?=[^\\s"'<>]*%(?:25){${ENCODING_INSPECTION_BUDGET}})[^\\s"'<>]+`,
  "gi",
);

// Inspect each permitted layer independently: in a raw query %26 belongs to
// the value; in an encoded query it terminates the value. Do not decode a raw
// value first and accidentally retain a credential suffix after its %26.
export const AUTH_URL_RULES = Object.freeze([
  Object.freeze({
    regex: overBudget,
    replacement: `$1${REDACTED_AUTH_SECRET}`,
  }),
  ...Array.from(
    { length: ENCODING_INSPECTION_BUDGET + 1 },
    (_, depth) => depth,
  ).flatMap((depth) => {
    const slash = encoded("/", depth);
    const query = encoded("?", depth);
    const amp = encoded("&", depth);
    const hash = encoded("#", depth);
    const equal = encoded("=", depth);
    const semi = encoded(";", depth);
    const queryValue = `(?:(?!${amp}|${hash}|${semi})[^&#;\\s"'<>])+`;
    // Where a query value ends at this layer: the same delimiters queryValue
    // stops at, or the end of the text.
    const valueEnd = `(?:${amp}|${hash}|${semi}|[&#;\\s"'<>]|$)`;
    const credentialParam = `(?:${ALWAYS_CREDENTIAL_PARAMS.join("|")})${equal}|access${equal}(?!${PLAIN_ACCESS_VALUE}${valueEnd})|code${equal}(?=${HANDOFF_CODE_VALUE}${valueEnd})`;
    const segment = `(?:(?!${slash}|${query}|${amp}|${hash}|${semi})[^/?#&;\\s"'<>])+`;
    const authPath = `auth${slash}jwt${slash}(?:invitation${slash}(?:accept|set-password)|verify)${slash}${segment}`;
    // Request URLs retain credentials even after an address-bar intake. These
    // paths feed xhr/fetch breadcrumbs, http.client/replay spans and NR AJAX.
    const accountPath = `accounts${slash}(?:accept-invitation|password-reset-confirm)${slash}${segment}`;
    const reviewPath = `model-hub${slash}review-links`;
    return [
      Object.freeze({
        regex: new RegExp(
          `((?:${query}|${amp}|${hash}|${semi})(?:${credentialParam}))${queryValue}`,
          "gi",
        ),
        replacement: `$1${REDACTED_AUTH_SECRET}`,
      }),
      Object.freeze({
        regex: new RegExp(
          `(${slash}(?:${authPath}|${accountPath}|${reviewPath}|shared|review)${slash})${segment}`,
          "gi",
        ),
        replacement: `$1${REDACTED_AUTH_SECRET}`,
      }),
    ];
  }),
]);

export const AUTH_URL_PATTERNS = Object.freeze(
  AUTH_URL_RULES.map(({ regex }) => new RegExp(regex.source, "i")),
);

export const hasCredentialUrl = (value) =>
  typeof value === "string" &&
  AUTH_URL_PATTERNS.some((rule) => rule.test(value));

export const AUTH_REPLAY_URL_BLOCKLIST = Object.freeze(
  AUTH_URL_PATTERNS.map((regex) =>
    Object.freeze({
      // PostHog's remote matcher constructs RegExp(source) without flags.
      // Expand literal ASCII letters, preserving escapes such as \\s.
      url: regex.source.replace(/\\.|[a-z]/gi, (part) =>
        part.startsWith("\\")
          ? part
          : `[${part.toLowerCase()}${part.toUpperCase()}]`,
      ),
      matching: "regex",
    }),
  ),
);

// PostHog masks /shared/:token, /auth/jwt/*, ONE_TIME_SECRET_PARAMS and
// PAGE_PARAMS (including /sos access=/refresh=) before calling Omega link
// redaction. These rules cover the remaining auth-url shapes (accounts/*
// request paths, model-hub/review-links, /review/, and the 43-char sign-in
// handoff code=) across encoding depths 0..8 without clobbering PostHog
// placeholders or PAGE_PARAMS policy.
export const POSTHOG_AUTH_FAST_CHECK =
  /(?:accept-invitation|password-reset-confirm|review-links|(?:\/|%(?:25)*2f)review(?:\/|%(?:25)*2f)|(?:[?&#;]|%(?:25)*(?:3f|26|23|3b))code(?:=|%(?:25)*3d))/i;

export const POSTHOG_AUTH_URL_RULES = Object.freeze(
  Array.from(
    { length: ENCODING_INSPECTION_BUDGET + 1 },
    (_, depth) => depth,
  ).flatMap((depth) => {
    const slash = encoded("/", depth);
    const query = encoded("?", depth);
    const amp = encoded("&", depth);
    const hash = encoded("#", depth);
    const equal = encoded("=", depth);
    const semi = encoded(";", depth);
    const queryValue = `(?:(?!${amp}|${hash}|${semi})[^&#;\\s"'<>])+`;
    const valueEnd = `(?:${amp}|${hash}|${semi}|[&#;\\s"'<>]|$)`;
    const credentialParam = `code${equal}(?=${HANDOFF_CODE_VALUE}${valueEnd})`;
    const segment = `(?:(?!${slash}|${query}|${amp}|${hash}|${semi})[^/?#&;\\s"'<>])+`;
    const accountPath = `accounts${slash}(?:accept-invitation|password-reset-confirm)${slash}${segment}`;
    const reviewPath = `model-hub${slash}review-links`;
    return [
      Object.freeze({
        regex: new RegExp(
          `((?:${query}|${amp}|${hash}|${semi})(?:${credentialParam}))${queryValue}`,
          "gi",
        ),
        replacement: `$1${REDACTED_AUTH_SECRET}`,
      }),
      Object.freeze({
        regex: new RegExp(
          `(${slash}(?:${accountPath}|${reviewPath}|review)${slash})${segment}`,
          "gi",
        ),
        replacement: `$1${REDACTED_AUTH_SECRET}`,
      }),
    ];
  }),
);
