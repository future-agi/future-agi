import { pixelsOf } from "./pictureSize";

/** An SVG with more letters, or more to draw, is only offered as a file. */
const MOST_LETTERS = 5_000_000;
const MOST_PARTS = 100_000;
/** Charts are a few levels deep. */
const DEEPEST = 200;

const NOT_COUNTED = Infinity;

// These take a browser longer than the number of their parts says.
const CUTS = /^(?:clippath|mask)$/;
const CUT_TIMES = 3;
const MASKED = 50;
const SEE_THROUGH = 5;

/** What is shown another way than its elements say, so it can't be counted. */
const DECLARES = /<!ENTITY|<!ATTLIST|<\?xml-stylesheet/i;
const REFERS_IN_STYLE = /url\(|\\|filter|@import/i;
const CANT_COUNT =
  /^(?:filter|foreignobject|feimage|link|set|animate(?:motion|transform|color)?)$/;
/** Elements that take over what their `href` names. */
const TAKES_OVER =
  /^(?:use|pattern|textpath|lineargradient|radialgradient|clippath|mask)$/;
const PICTURE = /^data:image\/(?:png|jpe?g);base64,/i;
const XLINK = "http://www.w3.org/1999/xlink";

const idOf = (reference) => {
  const id = reference.trim().slice(1);
  try {
    return decodeURIComponent(id);
  } catch {
    return id;
  }
};

/**
 * The ids an element refers to and what its look adds, or null when that can't
 * be told.
 */
function looksOf(element, name) {
  const ids = [];
  let extra = 0;
  for (const { name: attribute, localName, value } of element.attributes) {
    if (/^(?:data|aria)-/.test(attribute)) continue;
    if (value.includes("(") && value.includes("\\")) return null;
    if (localName === "filter" && value.trim() !== "none") return null;
    const isStyle = localName === "style";
    if (isStyle && /filter/i.test(value)) return null;
    if (localName === "mask" || (isStyle && /mask/i.test(value)))
      extra += MASKED;
    if (
      element.firstElementChild &&
      (localName === "opacity" ||
        (isStyle && /(?:^|[;\s])opacity/i.test(value)))
    )
      extra += SEE_THROUGH;
    for (const rest of value.split(/url\(/i).slice(1)) {
      const named = rest.split(")", 1)[0].replace(/["']/g, "").trim();
      if (!named.startsWith("#")) return null;
      ids.push(idOf(named));
    }
    if (localName === "href" && TAKES_OVER.test(name)) {
      if (/^\s*data:/i.test(value)) return null;
      if (value.trim().startsWith("#")) ids.push(idOf(value));
    }
  }
  return { ids, extra };
}

/** A picture inside the drawing counts by its pixels. */
function partsOfImage(element) {
  const source = (
    element.getAttribute("href") ??
    element.getAttributeNS(XLINK, "href") ??
    ""
  ).trim();
  // Nothing is loaded from elsewhere.
  if (!/^data:/i.test(source)) return 0;
  if (!PICTURE.test(source)) return NOT_COUNTED;
  const pixels = pixelsOf(source.replace(PICTURE, "").replace(/\s/g, ""));
  return pixels === null ? NOT_COUNTED : Math.floor(pixels / 1000);
}

/**
 * How much there is to draw in an SVG: its elements, long ones for more, and
 * each one again wherever another element takes it over. A short text can name
 * the same part many times. Infinity when it can't be told.
 */
export function partsOf(svg) {
  if (svg.length > MOST_LETTERS || DECLARES.test(svg)) return NOT_COUNTED;
  const drawing = new DOMParser().parseFromString(svg, "image/svg+xml");
  if (drawing.querySelector("parsererror")) return NOT_COUNTED;
  const byId = new Map();
  for (const element of drawing.querySelectorAll("[id]"))
    if (!byId.has(element.id)) byId.set(element.id, element);

  const counted = new Map();
  const count = (element, depth) => {
    if (depth > DEEPEST) return NOT_COUNTED;
    if (counted.has(element)) return counted.get(element);
    // Until it is counted: a part that contains itself.
    counted.set(element, NOT_COUNTED);
    const name = element.localName.toLowerCase();
    if (CANT_COUNT.test(name)) return NOT_COUNTED;
    if (name === "style" && REFERS_IN_STYLE.test(element.textContent))
      return NOT_COUNTED;
    const looks = looksOf(element, name);
    if (!looks) return NOT_COUNTED;
    let letters = 0;
    for (const { value } of element.attributes) letters += value.length;
    let parts = 1 + Math.floor(letters / 100) + looks.extra;
    if (name === "image") parts += partsOfImage(element);
    for (const id of looks.ids)
      if (byId.has(id)) parts += count(byId.get(id), depth + 1);
    let child = element.firstElementChild;
    const times = CUTS.test(name) ? CUT_TIMES : 1;
    while (child && parts <= MOST_PARTS) {
      parts += times * count(child, depth + 1);
      child = child.nextElementSibling;
    }
    counted.set(element, parts);
    return parts;
  };
  return drawing.documentElement ? count(drawing.documentElement, 0) : 0;
}

/** False for a drawing that is too much for the page. */
export const canBeDrawn = (svg) => partsOf(svg) <= MOST_PARTS;
