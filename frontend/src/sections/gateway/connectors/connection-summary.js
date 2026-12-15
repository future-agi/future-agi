import { customerParts } from "./connect-request";

// A hostname or URL cut after each run of dots and slashes: the places
// HostText lets it wrap, so "walkacct.api-us1.com" breaks only as
// "walkacct." / "api-us1." / "com", never inside a label (not at its hyphen).
const HOST_BREAKS = /(?<=[./])(?![./])/;
export function hostSegments(text) {
  return String(text ?? "").split(HOST_BREAKS);
}

// An ID, address or path cut the same way, and also after underscores, colons
// and at signs: "gid://shopify/Product/1" breaks only as "gid://" /
// "shopify/" / "Product/" / "1", "walk_dom_0001" only as "walk_" / "dom_" /
// "0001".
const ID_BREAKS = /(?<=[-./_:@])(?![-./_:@])/;
export function idSegments(text) {
  return String(text ?? "").split(ID_BREAKS);
}

// The mask before a stored key's last four characters, which the API gives
// as key_hint (never more of the key).
export const KEY_MASK = "••••";

// A stored key's masked ending, "••••0001", or null when the API gives no
// four-character hint.
export function maskedKey(server) {
  const hint = server?.key_hint;
  return typeof hint === "string" && hint.length === 4
    ? `${KEY_MASK}${hint}`
    : null;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];
const pad = (n) => String(n).padStart(2, "0");

// When a key was stored, always with its day: "Nov 25, 07:24 PM", and the
// year when it is not this year ("Dec 31, 2025, 11:59 PM"). A bare time
// would not say which day the key was stored or replaced. "" when unreadable.
export function connectedOnText(value, { now = Date.now() } = {}) {
  if (value === null || value === undefined || value === "") return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const hours = date.getHours();
  const clock = `${pad(hours % 12 === 0 ? 12 : hours % 12)}:${pad(
    date.getMinutes(),
  )} ${hours < 12 ? "AM" : "PM"}`;
  const day = `${MONTHS[date.getMonth()]} ${date.getDate()}`;
  return date.getFullYear() === new Date(now).getFullYear()
    ? `${day}, ${clock}`
    : `${day}, ${date.getFullYear()}, ${clock}`;
}

// Where a connection calls, in a few words for a sentence: a labelled host
// as its label and the part's label ("US region"), another host as itself
// ("walkacct.api-us1.com"); null when the app takes no host.
export function placeWords(provider, partValues) {
  const values = partValues || {};
  for (const part of customerParts(provider)) {
    const value = values[part.name];
    if (part.kind !== "host_selector" || typeof value !== "string") continue;
    if (!value.startsWith("https://")) continue;
    const host = value.slice("https://".length).split("/")[0];
    if (!host) continue;
    const label = (part.host_labels || {})[host];
    if (label)
      return part.label ? `${label} ${part.label.toLowerCase()}` : label;
    return host;
  }
  return null;
}

// The disconnect confirm's sentence, naming the key that is deleted and
// where it called: "The key ••••0001 (US region) is deleted, and agents can
// no longer call Mailgun's tools through the gateway."
export function disconnectKeyText(appName, provider, server) {
  const masked = maskedKey(server);
  const place = placeWords(provider, server?.part_values);
  const key = masked
    ? `The key ${masked}${place ? ` (${place})` : ""}`
    : place
      ? `The stored key (${place})`
      : "Its stored key";
  return `${key} is deleted, and agents can no longer call ${appName}'s tools through the gateway.`;
}

// Each customer-set part the server was added with, as the summary names it:
// a host selector reads as its region label and host, "US (api.mailgun.net)",
// or as the host alone (a shop, an account); any other part as its value.
export function connectionPlaces(provider, partValues) {
  const values = partValues || {};
  const places = [];
  for (const part of customerParts(provider)) {
    const value = values[part.name];
    if (typeof value !== "string" || value === "") continue;
    if (part.kind === "host_selector" && value.startsWith("https://")) {
      const host = value.slice("https://".length).split("/")[0];
      if (!host) continue;
      const label = (part.host_labels || {})[host];
      places.push({
        name: part.name,
        label: part.label || "Host",
        value: label ? `${label} (${host})` : host,
        host: true,
      });
      continue;
    }
    places.push({
      name: part.name,
      label: part.label || part.name,
      value,
      host: false,
    });
  }
  return places;
}

// The tools in one stable order, whether they come from the added server
// (the order the provider listed them in) or from the catalog: the catalog's
// own order first, then any tool it does not declare, by name. So the list
// reads the same before a disconnect and after it.
export function inCatalogOrder(tools, catalogTools) {
  const rank = new Map(
    (catalogTools || []).map((tool, index) => [tool?.name, index]),
  );
  return [...(tools || [])]
    .map((tool, index) => ({ tool, index }))
    .sort((a, b) => {
      const ra = rank.has(a.tool?.name) ? rank.get(a.tool.name) : Infinity;
      const rb = rank.has(b.tool?.name) ? rank.get(b.tool.name) : Infinity;
      if (ra !== rb) return ra - rb;
      const na = String(a.tool?.name ?? "");
      const nb = String(b.tool?.name ?? "");
      if (na !== nb) return na < nb ? -1 : 1;
      return a.index - b.index;
    })
    .map(({ tool }) => tool);
}
