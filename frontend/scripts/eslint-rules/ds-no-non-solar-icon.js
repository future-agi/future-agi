/* eslint-env node */
// Reject non-Solar Iconify icon sets (mdi:, eva:, mingcute:) in UI code.
// The Future AGI Design System standardizes on Solar icons (solar:*).

const DISALLOWED_PREFIXES = ["mdi:", "eva:", "mingcute:"];
const ICON_PROP_NAMES = new Set(["icon", "iconify", "iconName", "preTitleIcon"]);

const hasDisallowedPrefix = (value) =>
  typeof value === "string" &&
  DISALLOWED_PREFIXES.some((prefix) => value.startsWith(prefix));

const getStaticString = (node) => {
  if (!node) return null;
  if (node.type === "Literal" && typeof node.value === "string") {
    return node.value;
  }
  if (
    node.type === "TemplateLiteral" &&
    node.expressions.length === 0 &&
    node.quasis.length === 1
  ) {
    return node.quasis[0].value.cooked ?? node.quasis[0].value.raw;
  }
  return null;
};

const checkExpression = (context, expr) => {
  if (!expr) return;
  const direct = getStaticString(expr);
  if (hasDisallowedPrefix(direct)) {
    context.report({
      node: expr,
      message:
        "[DS] Non-Solar icon '{{name}}'. Use a Solar icon (solar:*) instead of mdi, eva, or mingcute.",
      data: { name: direct },
    });
    return;
  }
  if (expr.type === "ConditionalExpression") {
    checkExpression(context, expr.consequent);
    checkExpression(context, expr.alternate);
  } else if (expr.type === "LogicalExpression") {
    checkExpression(context, expr.left);
    checkExpression(context, expr.right);
  }
};

module.exports = {
  meta: {
    type: "problem",
    docs: {
      description:
        "Disallow mdi:, eva:, and mingcute: Iconify icon names; use solar:* instead.",
    },
    schema: [],
  },
  create(context) {
    return {
      JSXAttribute(node) {
        if (
          node.name?.type !== "JSXIdentifier" ||
          !ICON_PROP_NAMES.has(node.name.name)
        ) {
          return;
        }
        if (!node.value) return;
        if (node.value.type === "Literal") {
          checkExpression(context, node.value);
        } else if (node.value.type === "JSXExpressionContainer") {
          checkExpression(context, node.value.expression);
        }
      },
      Property(node) {
        const keyName =
          node.key?.type === "Identifier"
            ? node.key.name
            : node.key?.type === "Literal"
              ? node.key.value
              : null;
        if (!ICON_PROP_NAMES.has(keyName)) return;
        checkExpression(context, node.value);
      },
    };
  },
};
