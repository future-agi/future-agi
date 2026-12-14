// Flags bare right-anchored MUI <Drawer anchor="right"> usage outside the
// shared SideDrawer wrappers so new side panels standardize on
// src/components/side-drawer (480 / 640 / 960px clamped to 100vw).
const isRightAnchor = (attr) => {
  if (!attr || attr.type !== "JSXAttribute" || attr.name?.name !== "anchor") {
    return false;
  }
  const val = attr.value;
  if (!val) return false;
  if (val.type === "Literal") return val.value === "right";
  if (val.type === "JSXExpressionContainer") {
    return val.expression?.type === "Literal" && val.expression.value === "right";
  }
  return false;
};

module.exports = {
  meta: {
    type: "problem",
    schema: [],
    messages: {
      bareRightDrawer:
        "[DS] Use shared SideDrawer from src/components/side-drawer (size: sm | md | lg) instead of a bare right-anchored MUI Drawer.",
    },
  },
  create(context) {
    const muiDrawerLocals = new Set();

    return {
      ImportDeclaration(node) {
        const src =
          typeof node.source?.value === "string"
            ? node.source.value.replace(/^~/, "")
            : "";
        if (src === "@mui/material") {
          for (const spec of node.specifiers) {
            if (
              spec.type === "ImportSpecifier" &&
              spec.imported?.name === "Drawer"
            ) {
              muiDrawerLocals.add(spec.local.name);
            }
          }
        } else if (src === "@mui/material/Drawer") {
          for (const spec of node.specifiers) {
            if (spec.type === "ImportDefaultSpecifier") {
              muiDrawerLocals.add(spec.local.name);
            }
          }
        }
      },
      JSXOpeningElement(node) {
        if (node.name?.type !== "JSXIdentifier") return;
        if (!muiDrawerLocals.has(node.name.name)) return;
        if (node.attributes.some(isRightAnchor)) {
          context.report({ node, messageId: "bareRightDrawer" });
        }
      },
    };
  },
};
