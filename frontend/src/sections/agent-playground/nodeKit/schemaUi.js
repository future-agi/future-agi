// Readers of the ui_schema vocabulary (version 1). Every string is plain
// text, never HTML or markdown.
import { typeOfSchema } from "src/sections/common/ValueViewer/SchemaForm";

const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);
const text = (v) => (typeof v === "string" ? v : undefined);

/** The ui entry of one property (ignores everything but objects). */
export const uiOf = (ui, key) => (isObject(ui?.[key]) ? ui[key] : {});

/** Field order: `ui:order` (with "*" for the rest), else schema order. */
export function orderedKeys(properties, ui) {
  const keys = Object.keys(properties ?? {});
  const order = Array.isArray(ui?.["ui:order"]) ? ui["ui:order"] : null;
  if (!order) return keys;
  const listed = order.filter((k) => k !== "*" && keys.includes(k));
  const rest = keys.filter((k) => !listed.includes(k));
  const star = order.indexOf("*");
  if (star === -1) return [...listed, ...rest];
  const before = order.slice(0, star).filter((k) => listed.includes(k));
  const after = order.slice(star + 1).filter((k) => listed.includes(k));
  return [...before, ...rest, ...after];
}

const humanize = (key) => {
  const s = String(key ?? "")
    .replace(/_/g, " ")
    .trim();
  return s ? s[0].toUpperCase() + s.slice(1) : "";
};

/** Plain-text label, help and placeholder of a field. */
export const fieldText = (schema, ui, key) => ({
  label: text(ui?.["ui:title"]) ?? text(schema?.title) ?? humanize(key),
  help: text(ui?.["ui:help"]) ?? text(schema?.description),
  placeholder: text(ui?.["ui:placeholder"]),
});

/** `ui:visibleIf` against the sibling values; malformed rules show the field. */
export function isVisible(rule, siblings) {
  if (!isObject(rule) || typeof rule.field !== "string") return true;
  const value = siblings?.[rule.field];
  if (Array.isArray(rule.in)) return rule.in.includes(value);
  if (Array.isArray(rule.notIn)) return !rule.notIn.includes(value);
  if ("equals" in rule) return value === rule.equals;
  return true;
}

/** Array item header: `{index}` (1-based) and `{key}` of plain values. */
export function itemTitle(template, item, index, fallback) {
  if (typeof template !== "string" || !template) return fallback;
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (_, key) => {
    if (key === "index") return String(index + 1);
    const v = isObject(item) ? item[key] : undefined;
    return typeof v === "string" || typeof v === "number" ? String(v) : "";
  });
}

/** The `ui:fixedFooter` card as plain text, or null. */
export const fixedFooterOf = (ui) => {
  const f = ui?.["ui:fixedFooter"];
  if (!isObject(f)) return null;
  const title = text(f.title);
  return title ? { title, help: text(f.help) } : null;
};

export const optionsOf = (ui) =>
  isObject(ui?.["ui:options"]) ? ui["ui:options"] : {};

export const actionsOf = (ui) =>
  Array.isArray(ui?.["ui:actions"])
    ? ui["ui:actions"].filter((a) => typeof a === "string")
    : [];

export const isInline = (ui) => ui?.["ui:layout"] === "inline";

/** The schema's JSON type; `enum` for enumerations. */
export const kindOf = (schema, value) =>
  Array.isArray(schema?.enum) ? "enum" : typeOfSchema(schema, value);

/** True when an array's items describe something a list can render. */
export const hasUsableItems = (schema) => isObject(schema?.items);

/** True when an object schema lists its properties. */
export const hasProperties = (schema) =>
  isObject(schema?.properties) && Object.keys(schema.properties).length > 0;
