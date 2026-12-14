// Right-side detail and editor drawers use src/components/side-drawer
// (SideDrawer: DS widths 480 / 640 / 960, capped at the viewport, drawer
// stack and focus return). This flags a right-anchored MUI Drawer anywhere
// else. Bottom sheets and left rails (anchor "bottom" / "left", or no anchor,
// which MUI treats as left) stay on MUI Drawer and are not flagged.
//
// Screens that still use a raw right Drawer are listed in
// right-drawer-baseline.cjs; that list can only shrink.

const SOURCES = {
  "@mui/material": "Drawer",
  "@mui/material/Drawer": "default",
};

const sourceName = (node) =>
  typeof node.source?.value === "string"
    ? node.source.value.replace(/^~/, "")
    : null;

// True when the anchor value is, or may be, "right". Only a fixed side that
// is not "right" is safe: a value held in a variable or state may be "right".
const mayBeRight = (value) => {
  if (!value) return false;
  if (value.type === "Literal") return value.value === "right";
  if (value.type === "JSXExpressionContainer")
    return mayBeRight(value.expression);
  if (value.type === "TemplateLiteral") {
    return (
      value.expressions.length > 0 ||
      value.quasis.some((q) => q.value.cooked === "right")
    );
  }
  if (value.type === "ConditionalExpression") {
    return mayBeRight(value.consequent) || mayBeRight(value.alternate);
  }
  if (value.type === "JSXEmptyExpression") return false;
  return true;
};

module.exports = {
  meta: {
    type: "problem",
    schema: [],
    messages: {
      bare: '[DS] Right-side drawer: use SideDrawer from src/components/side-drawer (size sm 480 / md 640 / lg 960), not a raw MUI Drawer with anchor="right".',
    },
  },
  create(context) {
    const locals = new Set();
    const namespaces = new Set();
    return {
      ImportDeclaration(node) {
        const name = SOURCES[sourceName(node)];
        if (!name || node.importKind === "type") return;
        for (const spec of node.specifiers) {
          if (spec.type === "ImportNamespaceSpecifier") {
            namespaces.add(spec.local.name);
          } else if (spec.type === "ImportDefaultSpecifier") {
            if (name === "default") locals.add(spec.local.name);
          } else if ((spec.imported.name ?? spec.imported.value) === name) {
            locals.add(spec.local.name);
          }
        }
      },
      JSXOpeningElement(node) {
        const el = node.name;
        const isDrawer =
          (el.type === "JSXIdentifier" && locals.has(el.name)) ||
          (el.type === "JSXMemberExpression" &&
            el.object.type === "JSXIdentifier" &&
            namespaces.has(el.object.name) &&
            el.property.name === "Drawer");
        if (!isDrawer) return;
        const anchor = node.attributes.find(
          (a) => a.type === "JSXAttribute" && a.name.name === "anchor",
        );
        if (anchor && mayBeRight(anchor.value)) {
          // Report on the anchor so CI (added lines only) sees an anchor change.
          context.report({ node: anchor, messageId: "bare" });
        }
      },
    };
  },
};
