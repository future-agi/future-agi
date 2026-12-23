/**
 * How much there is to draw in an SVG picture. The page draws a picture in one
 * go and answers nothing meanwhile, so it asks first and shows a very large
 * one as text. The SVG is only read here: a parsed document is inert.
 */
export const MOST_PARTS = 100_000;

const XLINK = "http://www.w3.org/1999/xlink";
// These use a part once. A fill or a marker is used by every shape inside.
const USED_ONCE = new Set(["href", "clip-path", "mask", "filter"]);
// A blur or a mask takes about as long as this many shapes.
const SLOW = /\b(filter|mask)\b/;
const SLOW_PARTS = 50;
// Data that is one plain picture or a font, not a drawing of its own.
const PLAIN_DATA =
  /^(image\/(png|jpe?g|gif|webp)|font\/|application\/(x-)?font)/i;
const GRADIENT = /^(linear|radial)Gradient$/;
const ANIMATION = /^(set|animate)/;

/** True for text that can name parts in a way that isn't followed here. */
const isUnclear = (text) =>
  text.includes("\\") ||
  /--[\w-]+\s*:[^;}]*url\(/i.test(text) ||
  [...text.replace(/\s/g, "").matchAll(/data:([^,]*)/gi)].some(
    ([, type]) => !PLAIN_DATA.test(type),
  );

function decoded(name) {
  try {
    return decodeURIComponent(name);
  } catch {
    return name;
  }
}

/**
 * The number of parts an SVG draws; Infinity when that can't be told. Throws
 * for text that is no SVG.
 */
export function drawnParts(svg) {
  if (/<!ENTITY|<\?xml-stylesheet/i.test(svg)) return Infinity;
  const picture = new DOMParser().parseFromString(svg, "image/svg+xml");
  if (picture.querySelector("parsererror"))
    throw new Error("This picture can't be read.");

  const byId = new Map();
  for (const part of picture.querySelectorAll("[id]"))
    if (!byId.has(part.id)) byId.set(part.id, part);
  const named = (text) =>
    [...text.matchAll(/#([^\s"'();,]+)/g)]
      .map(([, name]) => byId.get(name) ?? byId.get(decoded(name)))
      .filter(Boolean);

  // Each part is counted once and its number kept, so this stays quick.
  const known = new Map();
  const count = (part) => {
    if (known.has(part)) return known.get(part);
    // Met again before it is counted: it would contain itself.
    known.set(part, Infinity);
    let parts = 1;
    let times = 1;
    for (const { localName, namespaceURI, value } of part.attributes) {
      // Notes of the program that made it, and labels: nothing is drawn.
      if (namespaceURI && namespaceURI !== XLINK) continue;
      if (/^(aria|data)-/.test(localName)) continue;
      if (part.localName === "a" && localName === "href") continue;
      if (isUnclear(value)) return Infinity;
      // Long outlines take longer than short ones.
      parts += value.length / 100;
      const others = named(value);
      if (others.length === 0) continue;
      // It changes what another part uses, for as long as it runs.
      if (ANIMATION.test(part.localName) && localName !== "href")
        return Infinity;
      const each = SLOW.test(`${localName}:${value}`) ? SLOW_PARTS : 1;
      for (const other of others) {
        if (USED_ONCE.has(localName)) parts += each * count(other);
        else times += each * count(other);
      }
    }
    if (part.localName === "style") {
      const rules = part.textContent;
      if (
        isUnclear(rules) ||
        named(rules).some((other) => !GRADIENT.test(other.localName))
      )
        return Infinity;
    }
    for (const child of part.childNodes)
      parts +=
        child.nodeType === 1 // an element
          ? count(child)
          : (child.nodeValue?.length ?? 0) / 100;
    known.set(part, parts * times);
    return parts * times;
  };
  return Math.floor(count(picture.documentElement));
}
