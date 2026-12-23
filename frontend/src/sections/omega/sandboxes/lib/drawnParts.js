/**
 * How much there is to draw in an SVG picture. The page draws a picture in one
 * go and answers nothing meanwhile, so it asks first. Only plain drawings can
 * be counted: shapes, text, gradients, patterns, clip paths and parts that are
 * used again. For anything else the answer is null and the picture is offered
 * as a download. The SVG is only read here: a parsed document is inert.
 */
export const MOST_PARTS = 100_000;
// The tile of a pattern is drawn anew for every shape it fills.
const PATTERN_PARTS = 10;
const TILE_SIZE = 100;
// A see-through group is drawn on a layer of its own. One inside another takes
// about as long as this many shapes.
const LAYER_PARTS = 100;

const SVG = "http://www.w3.org/2000/svg";
const XHTML = "http://www.w3.org/1999/xhtml";
const XLINK = "http://www.w3.org/1999/xlink";

const words = (text) => new Set(text.trim().split(/\s+/));
const ELEMENTS = words(`
  svg g defs symbol use switch a title desc metadata script style
  path rect circle ellipse line polyline polygon text tspan image
  linearGradient radialGradient stop pattern clipPath`);
const SHAPES = words("path rect circle ellipse line polyline polygon");
// Properties that draw nothing but the shape itself, whatever their value.
const PLAIN = words(`
  alignment-baseline baseline-shift clip-rule color color-interpolation
  color-rendering cursor direction display dominant-baseline enable-background
  fill-opacity fill-rule font font-family font-kerning font-size
  font-size-adjust font-stretch font-style font-variant font-variant-caps
  font-variant-ligatures font-variant-numeric font-weight image-rendering
  letter-spacing line-height overflow paint-order pointer-events
  shape-rendering stop-color stop-opacity stroke-dashoffset stroke-linecap
  stroke-linejoin stroke-miterlimit stroke-opacity stroke-width text-align
  text-anchor text-decoration text-rendering transform-origin
  transition visibility white-space word-spacing writing-mode`);
// These take a part of the picture as their value.
const PAINTS = new Set(["fill", "stroke"]);
const NOT_PLAIN = words(
  "filter mask marker marker-start marker-mid marker-end",
);
const OFF = new Set(["none", "normal", "auto", "inherit"]);
// With these, dashes and tiles are not measured in the units of the picture.
const STRETCHES = new Set(["pathLength", "vector-effect"]);
const OUTLINE = words("d points x1 x2 y1 y2 width height r rx ry");

const COLOR = /^(rgb|hsl)a?\([^()]*\)$/i;
const NAMED = /^url\(\s*(["']?)#([^\s"'()\\%]+)\1\s*\)$/i;
const LINK = /^\s*#([^\s\\%]+)\s*$/;
// An image inside the picture: a plain one, not a drawing of its own.
const PLAIN_DATA = /^\s*data:image\/(png|jpe?g|gif|webp)[;,]/i;
// Of these, one may take its colours over from another.
const INHERITS = /^(linear|radial)Gradient$/;

class NotPlain extends Error {}
const notPlain = () => {
  throw new NotPlain();
};

/** The name of the part that a colour or a clip path uses, or null. */
function namedPart(value) {
  const text = value.trim();
  if (!text.includes("(") && !text.includes("\\")) return null;
  if (COLOR.test(text)) return null;
  return NAMED.exec(text)?.[2] ?? notPlain();
}

const isOff = (value) => OFF.has(value.trim().toLowerCase());

/** The length of one round of dashes: "5,2" -> 7. 0 for a whole line. */
function dashLength(value) {
  if (isOff(value)) return 0;
  const lengths = value
    .trim()
    .split(/[\s,]+/)
    .map((one) => {
      return Number(one.replace(/px$/, ""));
    });
  if (!lengths.every((one) => one >= 0)) notPlain();
  return lengths.reduce((sum, one) => sum + one, 0);
}

/** At most how long the outline of a shape is, from the numbers in it. */
function outlineLength(shape) {
  let sum = 0;
  let arcs = false;
  for (const { localName, value } of shape.attributes) {
    if (!OUTLINE.has(localName)) continue;
    if (localName !== "d" && /[a-z%]/i.test(value.replace(/px$|e/i, "")))
      notPlain(); // a percentage or another unit
    arcs ||= localName.startsWith("r") || /a/i.test(value);
    for (const number of value.match(/\d*\.?\d+(e[-+]?\d+)?/gi) ?? [])
      sum += Number(number);
  }
  // Every point ends one line and starts the next. An arc is longer.
  return sum * (arcs ? 7 : 2);
}

const numbers = (text) =>
  text
    .trim()
    .split(/[\s,]+/)
    .map(Number);

/** True when something in the picture may be drawn larger than it says. */
function enlarges(picture) {
  const root = picture.documentElement;
  const [, , width, height] = numbers(root.getAttribute("viewBox") ?? "");
  if (root.hasAttribute("viewBox"))
    if (!(width >= TILE_SIZE && height >= TILE_SIZE)) return true;
  if (picture.querySelector("svg svg, :not(svg)[viewBox]")) return true;
  return [...picture.querySelectorAll("[transform]")].some((part) => {
    const text = part.getAttribute("transform");
    if (/matrix|skew/.test(text)) return true;
    return text
      .split("scale")
      .slice(1)
      .some((scale) =>
        numbers(scale.split(")", 1)[0].replace("(", " ")).some(
          (one) => !(Math.abs(one) <= 1),
        ),
      );
  });
}

/** Hatches of a chart are small tiles. A large one takes as long as a picture. */
const isSmallTile = (pattern) =>
  pattern.getAttribute("patternUnits") === "userSpaceOnUse" &&
  ["width", "height"].every(
    (side) => Number(pattern.getAttribute(side) ?? "none") <= TILE_SIZE,
  ) &&
  !["patternTransform", "patternContentUnits", "href", "xlink:href"].some(
    (name) => pattern.hasAttribute(name),
  );

const nothingUsed = () => ({
  paints: [],
  clips: [],
  dashes: [],
  opacities: [],
  stretches: false,
});
const isLayer = (used) => used.opacities.some((value) => Number(value) !== 1);

/** "a: b; c: d" -> what it uses, added to `used`. */
function readStyle(text, used) {
  if (text.includes("\\")) notPlain();
  for (const line of text.split(";")) {
    const at = line.indexOf(":");
    const property = line.slice(0, Math.max(at, 0)).trim().toLowerCase();
    const value = line
      .slice(at + 1)
      .replace("!important", "")
      .trim();
    if (at === -1 && value === "") continue;
    if (PAINTS.has(property)) used.paints.push(namedPart(value));
    else if (property === "clip-path") used.clips.push(namedPart(value));
    else if (property === "opacity") used.opacities.push(value);
    else if (property === "stroke-dasharray")
      used.dashes.push(dashLength(value));
    else if (STRETCHES.has(property) || property === "transform")
      used.stretches = true;
    else if (!PLAIN.has(property) && !property.startsWith("-inkscape-"))
      if (!isOff(value)) notPlain();
  }
}

/** The declarations of each rule of a style sheet. */
function readSheet(text) {
  // Next to these, what looks like a comment may be none.
  if (text.includes("/*") && /["'(]/.test(text)) notPlain();
  const rules = text
    .split("*/")
    .map((piece) => piece.split("/*", 1)[0])
    .join(" ")
    .split("}");
  if (rules.pop().trim() !== "") notPlain();
  return rules.map((rule) => {
    const at = rule.indexOf("{");
    const selectors = rule.slice(0, at);
    // Rules inside rules, and selectors that look at much of the picture.
    if (at === -1 || /[@(~+\\]/.test(selectors)) notPlain();
    return rule.slice(at + 1);
  });
}

/**
 * The number of parts an SVG draws, or null when that can't be told. Throws
 * for text that is no SVG.
 */
export function drawnParts(svg) {
  if (/<!ENTITY|<\?xml-stylesheet/i.test(svg)) return null;
  const picture = new DOMParser().parseFromString(svg, "image/svg+xml");
  if (picture.querySelector("parsererror"))
    throw new Error("This picture can't be read.");

  const byId = new Map();
  for (const part of picture.querySelectorAll("[id]"))
    if (!byId.has(part.id)) byId.set(part.id, part);

  // What a part draws each time it is used: { parts, shapes, layers }. It may not use
  // others itself, so nothing is multiplied twice.
  const sizes = new Map();
  const getPart = (name) => byId.get(name) ?? notPlain();
  const sizeOf = (name) => {
    const part = getPart(name);
    if (!sizes.has(part)) {
      sizes.set(part, null); // Met again before it is counted: a circle.
      sizes.set(part, count(part, true));
    }
    return sizes.get(part) ?? notPlain();
  };
  const partsOf = (names) =>
    names.filter(Boolean).reduce((sum, name) => sum + sizeOf(name).parts, 0);

  let stretches = false;
  let dashed = false;
  let tiled = false;
  const lengths = new Map();
  const lengthOf = (part) => {
    if (!lengths.has(part)) {
      const shapes = [part, ...part.querySelectorAll("*")];
      if (
        !shapes.every(({ localName: name }) => SHAPES.has(name) || name === "g")
      )
        notPlain();
      lengths.set(
        part,
        shapes.reduce((sum, shape) => sum + outlineLength(shape), 0),
      );
    }
    return lengths.get(part);
  };
  // Fine dashes on a long line take longer than the line.
  const dashParts = (part, links, dashes) => {
    if (dashes.length === 0) return 0;
    dashed = true;
    const drawn = part.localName === "use" ? links.map(getPart) : [part];
    const length = drawn.reduce((sum, one) => sum + lengthOf(one), 0);
    return length / Math.min(...dashes) / 100;
  };

  function count(part, isUsed = false) {
    if (part.namespaceURI === XHTML) notPlain();
    if (part.namespaceURI === SVG && !ELEMENTS.has(part.localName)) notPlain();
    const used = nothingUsed();
    const links = [];
    let parts = part.localName === "pattern" ? PATTERN_PARTS : 1;
    let shapes = 1;
    let layers = 0;
    if (part.localName === "pattern" && isUsed) {
      if (!isSmallTile(part)) notPlain();
      tiled = true;
    }
    for (const { localName, namespaceURI, value } of part.attributes) {
      // Long outlines take longer than short ones.
      parts += value.length / 100;
      if (localName === "href" && (!namespaceURI || namespaceURI === XLINK)) {
        if (part.localName === "use" || INHERITS.test(part.localName))
          links.push(LINK.exec(value)?.[1] ?? notPlain());
        else if (part.localName === "image" && !PLAIN_DATA.test(value))
          notPlain();
      }
      if (namespaceURI) continue;
      if (localName === "style") readStyle(value, used);
      else if (PAINTS.has(localName)) used.paints.push(namedPart(value));
      else if (localName === "clip-path") used.clips.push(namedPart(value));
      else if (localName === "opacity") used.opacities.push(value);
      else if (localName === "stroke-dasharray")
        used.dashes.push(dashLength(value));
      else if (STRETCHES.has(localName)) used.stretches = true;
      else if (NOT_PLAIN.has(localName) && !isOff(value)) notPlain();
    }
    stretches ||= used.stretches;
    parts += dashParts(part, links, used.dashes.filter(Boolean));
    if (isUsed) {
      const others = [...used.paints, ...used.clips].filter(Boolean);
      if (others.length > 0) notPlain();
      if (links.length > 0 && !INHERITS.test(part.localName)) notPlain();
    }
    parts += partsOf(used.clips) + partsOf(links);
    for (const name of links) {
      shapes += sizeOf(name).shapes;
      layers += sizeOf(name).layers;
    }
    for (const child of part.childNodes) {
      if (child.nodeType === 1) {
        const inside = count(child, isUsed);
        parts += inside.parts;
        shapes += inside.shapes;
        layers += inside.layers;
      } else parts += (child.nodeValue?.length ?? 0) / 100;
    }
    if (isLayer(used) && !SHAPES.has(part.localName)) {
      parts += layers * LAYER_PARTS;
      layers += 1;
    }
    // Every shape inside is painted with it.
    parts += shapes * partsOf(used.paints);
    return { parts, shapes, layers };
  }

  try {
    const everywhere = nothingUsed();
    let rules = 0;
    for (const sheet of picture.querySelectorAll("style"))
      for (const rule of readSheet(sheet.textContent)) {
        readStyle(rule, everywhere);
        rules += 1;
      }
    // Dashes are only measured where they are asked for.
    if (everywhere.dashes.some(Boolean)) notPlain();
    const { parts, shapes } = count(picture.documentElement);
    if ((dashed || tiled) && (stretches || everywhere.stretches)) notPlain();
    if (tiled && enlarges(picture)) notPlain();
    const each =
      (isLayer(everywhere) ? LAYER_PARTS : 0) +
      rules / 100 +
      partsOf(everywhere.paints) +
      partsOf(everywhere.clips);
    return Math.floor(parts + shapes * each);
  } catch (error) {
    if (error instanceof NotPlain) return null;
    throw error;
  }
}
