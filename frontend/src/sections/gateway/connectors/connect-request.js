// What the Integrations page sends to connect an app, built only from the
// catalog API's provider card: the add-from-catalog body, and the body
// for the credential vault (POST /agentcc/mcp/credentials/). Plain
// functions with no imports, so the fixture generator can run them in
// node and replay the bodies against the real views.

// The vault keeps a secret exactly as sent and refuses one with surrounding
// spaces or control characters, or longer than this (mcp_credentials.py).
const MAX_KEY_CHARS = 8192;
// The catalog API's rule for a URL variable value (connector_catalog.py):
// 1-253 printable ASCII, no space.
const URL_VARIABLE_VALUE = /^[!-~]{1,253}$/;
// A control character (U+0000-U+001F or DEL), which the vault refuses.
const hasControlCharacter = (value) =>
  [...value].some((ch) => ch.charCodeAt(0) < 0x20 || ch.charCodeAt(0) === 0x7f);

// The catalog's sign-in kinds (catalog-model.js isSignInCredential), here
// too so this file keeps no imports.
const SIGN_IN_KINDS = new Set(["oauth", "oauth2", "mcp_oauth"]);
const isSignIn = (credential) => SIGN_IN_KINDS.has(credential?.kind);
const isManagedVendor = (credential) =>
  credential?.kind === "managed_vendor" ||
  credential?.managed_by_platform === true;

// Whether a provider's credential is a key the admin stores now (one shared
// secret for the org); "none" and "managed_vendor" need nothing, and a sign-in
// takes no key.
export function needsKey(credential) {
  return (
    credential?.mode === "shared" &&
    !isSignIn(credential) &&
    !isManagedVendor(credential)
  );
}

// The key parts the card declares beyond one key. A part each customer sets
// (credential.customer_parts: an API region, an organization ID) is plain
// config the add takes as part_values; a key that is HTTP Basic's user and
// password (credential.parts) is two secrets the add takes as
// credential.parts, by header name.
export const customerParts = (provider) =>
  provider?.credential?.customer_parts || [];
export const secretParts = (provider) => provider?.credential?.parts || [];

const HOST_SELECTOR = "host_selector";

// The values a customer part can take when the card fixes them: a host
// selector whose host is one of its hosts exactly (host_match "exact",
// Mailgun's regions), and the value is https://<host>. Any other part is
// typed: a host selector that takes the customer's own host under the
// vendor's domain (an account or a shop), one that also takes a port, or one
// that does not say. A host the record labels (Mailgun's US and EU) reads as
// its label; one it does not label reads as the host. No choice is made for
// the person.
export function partChoices(part) {
  if (
    part?.kind === HOST_SELECTOR &&
    part.host_match === "exact" &&
    Array.isArray(part.hosts) &&
    part.hosts.length > 0 &&
    !(part.ports || []).length
  ) {
    const labels = part.host_labels || {};
    return part.hosts.map((host) => ({
      value: `https://${host}`,
      label: labels[host] || host,
    }));
  }
  return null;
}

// The server's host selector rule, rule for rule
// (mcp_credential_placement.host_selector_problem and, for a REST provider,
// rest_host_selector_problem; credtemplate.CheckHostSelector in the
// gateway), and the record's host match: "subdomain" is a host under one of
// the hosts, never the domain itself; "exact" is one of them. In words for
// the person typing, never repeating the value.
const HOST_LABEL = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/;
const HOST_PATH = /^(?:\/[A-Za-z0-9._~-]*)*$/;
const PORT = /^[1-9][0-9]{0,4}$/;

function hostIsIP(host) {
  if (host.includes(":")) return true;
  const last = host.slice(host.lastIndexOf(".") + 1);
  return last.startsWith("0x") || /^[0-9]+$/.test(last);
}

export function hostProblem(part, value, rest) {
  const hosts = part.hosts || [];
  const hostMatch = part.host_match || part.hostMatch || "";
  const selfHosted = hostMatch === "self_hosted";
  const example =
    part.placeholder ||
    (selfHosted
      ? "https://instance.your-company.com"
      : hosts[0]
        ? `https://<your name>.${hosts[0]}`
        : "");
  const offDomain = selfHosted
    ? `Enter your own instance URL, such as ${example}.`
    : hostMatch === "subdomain"
      ? `Enter your own address under ${hosts.join(" or ")}, such as ${example}.`
      : `Enter an address on ${hosts.join(" or ")}.`;
  if (!value.startsWith("https://")) return "Start the address with https://.";
  if (/[?#\\%@]/.test(value)) {
    return "Enter the address alone, with no user name, query or fragment.";
  }
  const after = value.slice("https://".length);
  const slash = after.indexOf("/");
  const authority = slash < 0 ? after : after.slice(0, slash);
  const path = slash < 0 ? "" : after.slice(slash);
  if (authority.startsWith("[")) return "Enter a host name, not an IP address.";
  const colon = authority.indexOf(":");
  if (colon >= 0) {
    const port = authority.slice(colon + 1);
    if (!PORT.test(port) || !(part.ports || []).includes(Number(port))) {
      return "Leave out the port.";
    }
  }
  const host = (
    colon < 0 ? authority : authority.slice(0, colon)
  ).toLowerCase();
  if (!host || host.endsWith(".") || host.length > 253) return offDomain;
  if (hostIsIP(host)) return "Enter a host name, not an IP address.";
  if (!host.split(".").every((label) => HOST_LABEL.test(label))) {
    return "Use only letters, digits, hyphens and dots in the host.";
  }
  if (selfHosted) {
    if (!host.includes(".")) {
      return "Enter a fully qualified domain name for your self-hosted instance.";
    }
    if (isBlockedSelfHostedTarget(host)) {
      return "Enter your own instance URL, not a public demo, sandbox, or placeholder host.";
    }
  } else if (!hosts.some((h) => host === h || host.endsWith(`.${h}`))) {
    return offDomain;
  }
  if (!HOST_PATH.test(path)) {
    return "Use only letters, digits and . _ ~ - in the path.";
  }
  if (path.split("/").some((seg) => seg === "." || seg === "..")) {
    return "Enter a path with no . or .. segment.";
  }
  if (rest && value !== value.toLowerCase()) {
    return "Write the address in lower case.";
  }
  if (rest && slash >= 0) {
    return "Enter the address with no path or trailing slash.";
  }
  if (!selfHosted && hostMatch === "exact" && !hosts.includes(host)) {
    return offDomain;
  }
  if (!selfHosted && hostMatch === "subdomain" && hosts.includes(host)) {
    return offDomain;
  }
  return null;
}

const BLOCKED_SELF_HOSTED_HOSTS = new Set([
  "moodledemo.net",
  "ci.jenkins.io",
  "meta.discourse.org",
  "dev.coder.com",
  "registry.goharbor.io",
  "try.access.worldpay.com",
  "codeberg.org",
  "ci.woodpecker-ci.org",
  "gerrit-review.googlesource.com",
]);

function isBlockedSelfHostedTarget(host) {
  if (
    host === "localhost" ||
    host.endsWith(".test") ||
    host.endsWith(".invalid") ||
    host.endsWith(".localhost")
  ) {
    return false;
  }
  if (BLOCKED_SELF_HOSTED_HOSTS.has(host) || host.endsWith(".moodledemo.net")) {
    return true;
  }
  return host.split(".").some(
    (label) =>
      label === "demo" ||
      label === "sandbox" ||
      label === "example" ||
      label.startsWith("demo-") ||
      label.startsWith("sandbox-") ||
      label.startsWith("your-"),
  );
}

// The drawer always starts with "Connected to <App>." When there is a
// host to name, add its region label ("US region.") or the host itself.
export function connectedText(appName, provider, partValues) {
  const connected = `Connected to ${appName}.`;
  const values = partValues || {};
  for (const part of customerParts(provider)) {
    const value = values[part.name];
    if (part.kind !== HOST_SELECTOR || typeof value !== "string") continue;
    if (!value.startsWith("https://")) continue;
    const host = value.slice("https://".length).split("/")[0];
    if (!host) continue;
    const label = (part.host_labels || {})[host];
    const noun = label && part.label ? ` ${part.label.toLowerCase()}` : "";
    return `${connected} ${label || host}${noun}.`;
  }
  return connected;
}

// The body for POST apps/{app}/add/: the provider, the URL variables the
// user filled in, and the key the user typed for a provider that takes one
// (the add lists the provider's tools with that key and stores it in
// the vault in the same write). An empty field is left out, so the catalog's
// default (if any) applies; a name the provider does not declare is never
// sent. The key is sent exactly as typed, as credential.value; where it goes
// comes from the catalog, never from the request, and a provider that needs
// no key is sent none (the add refuses one). A key provider is added in the
// API's default account mode, one shared account for the org; a sign-in
// provider is added in `mode` ("user": each person's own account, or
// "agent": one for the org), with no credential, which the sign-in brings.
export function addRequestBody(
  provider,
  values = {},
  key = "",
  mode = null,
  partValues = {},
  secrets = {},
  extra = null,
) {
  const urlVariables = {};
  for (const variable of provider.url_variables || []) {
    const value = values[variable.name];
    if (typeof value === "string" && value !== "") {
      urlVariables[variable.name] = value;
    }
  }
  const body = { provider: provider.id, url_variables: urlVariables };
  if (extra?.connectionScope) {
    body.connection_scope = extra.connectionScope;
  }
  if (isManagedVendor(provider.credential)) {
    return body;
  }
  if (isSignIn(provider.credential)) {
    if (mode) body.mode = mode;
    return body;
  }
  // Each customer part the provider declares, by name, with its value;
  // a name it does not declare is never sent.
  const parts = {};
  for (const part of customerParts(provider)) {
    const value = partValues[part.name];
    if (typeof value === "string" && value !== "") parts[part.name] = value;
  }
  if (Object.keys(parts).length > 0) body.part_values = parts;
  if (secretParts(provider).length > 0) {
    // A two-part key goes by header name, instead of one value.
    if (needsKey(provider.credential)) {
      const held = {};
      for (const part of secretParts(provider)) {
        const value = secrets[part.name];
        if (typeof value === "string" && value !== "") held[part.name] = value;
      }
      if (Object.keys(held).length > 0) body.credential = { parts: held };
    }
  } else if (
    needsKey(provider.credential) &&
    typeof key === "string" &&
    key !== ""
  ) {
    body.credential = { value: key };
  }
  return body;
}

// The catalog's pattern, matched whole, as the server's re.fullmatch does.
// A pattern the browser cannot compile is left to the server to check.
function matchesPattern(pattern, value) {
  try {
    return new RegExp(`^(?:${pattern})$`).test(value);
  } catch {
    return true;
  }
}

// Per-field problems with the URL variables the user typed, by variable
// name; empty when the add can be sent. The server checks the same rules.
export function urlVariableProblems(provider, values = {}) {
  const problems = {};
  for (const variable of provider.url_variables || []) {
    const value = values[variable.name] ?? "";
    if (value === "") {
      if (variable.default == null) problems[variable.name] = "Required.";
    } else if (!URL_VARIABLE_VALUE.test(value)) {
      problems[variable.name] =
        "Use printable characters with no space, at most 253.";
    } else if (!matchesPattern(variable.pattern, value)) {
      problems[variable.name] = `Does not match ${variable.pattern}`;
    }
  }
  return problems;
}

// Per-part problems with the customer parts the user filled in, by part
// name; empty when the add can be sent. Every declared part is required (the
// server refuses an add without one). A part with fixed choices takes one of
// them; any other takes the rule a URL variable value takes, and a typed host
// selector the server's host rule as well.
export function partValueProblems(provider, partValues = {}) {
  const problems = {};
  for (const part of customerParts(provider)) {
    const value = partValues[part.name] ?? "";
    const problem = partValueProblem(provider, part, value);
    if (problem) problems[part.name] = problem;
  }
  return problems;
}

// One part's problem with its value, or null (partValueProblems).
export function partValueProblem(provider, part, value = "") {
  const choices = partChoices(part);
  if (value === "") return choices ? "Choose one." : "Required.";
  if (choices) {
    return choices.some((choice) => choice.value === value)
      ? null
      : "Choose one of the listed values.";
  }
  if (!URL_VARIABLE_VALUE.test(value)) {
    return "Use printable characters with no space, at most 253.";
  }
  if (part.kind === HOST_SELECTOR) {
    return hostProblem(part, value, provider?.kind === "rest");
  }
  return null;
}

// Why a typed key cannot be stored, or null. The vault never trims or
// alters a key, so a pasted line break is reported, not removed.
export function keyProblem(value) {
  if (!value) return "Enter the key.";
  if (value !== value.trim()) {
    return "Remove the spaces or line breaks at the start or end of the key.";
  }
  if (hasControlCharacter(value)) {
    return "Remove the line break or other control character inside the key.";
  }
  if (value.length > MAX_KEY_CHARS) {
    return `A key can be at most ${MAX_KEY_CHARS} characters.`;
  }
  return null;
}

// The vault body for a provider's shared key. A header key goes by its
// header name (none for a bearer token, which the vault puts in
// Authorization); a key in a query parameter or a URL variable goes by
// where it goes and its name. Constant parts are never sent: the gateway
// adds them from the catalog entry the server's catalog_ref names.
export function credentialRequestBody(serverId, credential, value) {
  const body = { server_id: serverId, kind: credential.kind };
  if (credential.in && credential.in !== "header") {
    body.in = credential.in;
    body.name = credential.name;
  } else if (credential.header_name) {
    body.header_name = credential.header_name;
  }
  return { ...body, value, scope: "shared" };
}

// Why a typed OAuth client secret cannot be stored, or null: the vault's own
// rules for a secret (as keyProblem), never trimmed or altered.
export function clientSecretProblem(value) {
  if (!value) return "Enter the client secret.";
  if (value !== value.trim()) {
    return "Remove the spaces or line breaks at the start or end of the secret.";
  }
  if (hasControlCharacter(value)) {
    return "Remove the line break or other control character inside the secret.";
  }
  if (value.length > MAX_KEY_CHARS) {
    return `A secret can be at most ${MAX_KEY_CHARS} characters.`;
  }
  return null;
}

// A refusal's message from the API, never one that repeats what was typed.
export function refusalText(error, typed) {
  const message =
    (typeof error?.message === "string" && error.message) ||
    (typeof error?.detail === "string" && error.detail) ||
    "Something went wrong. Try again.";
  return typed && message.includes(typed)
    ? "The server refused the request."
    : message;
}

// The refusal comparison is exact, never normalized or included in copy.
// Callers keep refusedValue only in the lifetime of the credential form.
export function keySubmissionProblem(value, refusedValue) {
  return (
    keyProblem(value) ||
    (refusedValue && refusedValue === value
      ? "Enter a different API key."
      : null)
  );
}
