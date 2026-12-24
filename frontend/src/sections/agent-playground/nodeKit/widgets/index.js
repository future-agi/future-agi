// Widget registry. A widget is reusable across node types, never per node.
// `ui:widget` names one; an unknown name falls back to the built-in widget for
// the field's schema type (one logger.warn), so the form never blocks.
import logger from "src/utils/logger";
import {
  JsonWidget,
  NumberWidget,
  SegmentedWidget,
  SelectWidget,
  SwitchWidget,
  TextWidget,
  TextareaWidget,
} from "./builtins";
import { hasProperties, hasUsableItems, kindOf } from "../schemaUi";

// "list" and "group" are structural: SchemaConfigForm renders them itself.
export const STRUCTURAL_WIDGETS = Object.freeze(["list", "group"]);

const BUILTIN_WIDGETS = Object.freeze({
  text: TextWidget,
  textarea: TextareaWidget,
  number: NumberWidget,
  switch: SwitchWidget,
  select: SelectWidget,
  segmented: SegmentedWidget,
  json: JsonWidget,
});

const registered = new Map();
const warned = new Set();

/** Register a reusable widget (node PRs add e.g. "variable-ref"). */
export function registerWidget(name, component) {
  if (typeof name === "string" && name && component)
    registered.set(name, component);
}

export function unregisterWidget(name) {
  registered.delete(name);
}

/** The built-in widget (or structural kind) for a schema type. */
export function defaultWidgetFor(schema, value) {
  switch (kindOf(schema, value)) {
    case "enum":
      return "select";
    case "boolean":
      return "switch";
    case "number":
    case "integer":
      return "number";
    case "object":
      return hasProperties(schema) ? "group" : "json";
    case "array":
      return hasUsableItems(schema) ? "list" : "json";
    default:
      return "text";
  }
}

// The fallback for an unknown `ui:widget`: strings get a textarea.
const fallbackWidgetFor = (schema, value) => {
  const name = defaultWidgetFor(schema, value);
  return name === "text" ? "textarea" : name;
};

/**
 * Resolve a field's widget.
 * @returns {{name: string, Component: Function|null, structural: boolean}}
 */
export function resolveWidget(requested, schema, value) {
  let name = requested;
  if (typeof name === "string" && name) {
    const known =
      registered.has(name) ||
      Object.hasOwn(BUILTIN_WIDGETS, name) ||
      STRUCTURAL_WIDGETS.includes(name);
    if (!known) {
      if (!warned.has(name)) {
        warned.add(name);
        logger.warn(
          `[nodeKit] Unknown widget "${name}"; using the built-in widget for the field type.`,
        );
      }
      name = fallbackWidgetFor(schema, value);
    }
  } else {
    name = defaultWidgetFor(schema, value);
  }
  if (STRUCTURAL_WIDGETS.includes(name))
    return { name, Component: null, structural: true };
  return {
    name,
    Component: registered.get(name) ?? BUILTIN_WIDGETS[name],
    structural: false,
  };
}
