import _ from "lodash";
import { CONDITIONAL_TEMPLATE_FORMAT_VALUES, NODE_TYPES } from "./constants";

/** "Ask.response", "Ask.response.text" and "Ask.response[0]" are one output. */
const renameReference = (ref, oldRef, newRef) => {
  if (typeof ref !== "string" || !ref.startsWith(oldRef)) return ref;
  const path = ref.slice(oldRef.length);
  return path === "" || /^[.[]/.test(path) ? `${newRef}${path}` : ref;
};

/** Renames the output inside the "{{...}}" placeholders of a text only. */
const renameInText = (text, oldRef, newRef) =>
  text.replace(/\{\{([^{}]*)\}\}/g, (placeholder, inner) => {
    const ref = inner.trim();
    const renamed = renameReference(ref, oldRef, newRef);
    return renamed === ref ? placeholder : `{{${renamed}}}`;
  });

const mapStrings = (value, change) => {
  if (typeof value === "string") return change(value);
  if (Array.isArray(value)) {
    return value.map((item) => mapStrings(item, change));
  }
  if (_.isPlainObject(value)) {
    return _.mapValues(value, (item) => mapStrings(item, change));
  }
  return value;
};

const mapKey = (object, key, change) =>
  _.isPlainObject(object) && key in object
    ? { ...object, [key]: change(object[key]) }
    : object;

const mapList = (list, change) =>
  Array.isArray(list) ? list.map(change) : list;

// Where a step's settings name another step. Everything else (plain values,
// code) is the author's and stays as it is.
const STEP_REFERENCES = {
  // Each side of a condition is a single "{{reference}}" or a plain value,
  // unless the condition or its branch uses mustache or jinja2 templates.
  [NODE_TYPES.CONDITIONAL]: (config, oldRef, newRef) => {
    const renameSingleRef = (side) =>
      typeof side === "string" && /^\s*\{\{[^{}]*\}\}\s*$/.test(side)
        ? renameInText(side, oldRef, newRef)
        : side;
    const renameTemplateSide = (side) =>
      typeof side === "string" ? renameInText(side, oldRef, newRef) : side;
    return mapKey(config, "branches", (branches) =>
      mapList(branches, (branch) =>
        mapKey(branch, "conditions", (conditions) =>
          mapList(conditions, (condition) => {
            const format =
              condition?.template_format || branch?.template_format;
            const renameSide = CONDITIONAL_TEMPLATE_FORMAT_VALUES.includes(
              format,
            )
              ? renameTemplateSide
              : renameSingleRef;
            return mapKey(
              mapKey(condition, "left", renameSide),
              "right",
              renameSide,
            );
          }),
        ),
      ),
    );
  },
  // An evaluator maps its inputs to references without braces.
  eval: (config, oldRef, newRef) =>
    mapKey(config, "evaluators", (evaluators) =>
      mapList(evaluators, (evaluator) =>
        mapKey(evaluator, "mapping", (mapping) =>
          _.isPlainObject(mapping)
            ? _.mapValues(mapping, (ref) =>
                renameReference(ref, oldRef, newRef),
              )
            : mapping,
        ),
      ),
    ),
};

/**
 * The settings of a step after an output it uses ("Ask.response") was renamed.
 * The server connects steps by these names, so an old name cuts the step off.
 */
export function renameSettingsReferences(node, oldRef, newRef) {
  const config = node?.data?.config;
  if (node?.type === NODE_TYPES.HTTP_REQUEST) {
    return mapStrings(config, (text) => renameInText(text, oldRef, newRef));
  }
  const rename = Object.prototype.hasOwnProperty.call(
    STEP_REFERENCES,
    node?.type,
  )
    ? STEP_REFERENCES[node.type]
    : null;
  return rename ? rename(config, oldRef, newRef) : config;
}
