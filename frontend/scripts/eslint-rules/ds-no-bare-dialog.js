// Vite and tsconfig resolve ~package to node_modules/package.
const packageSource = ({ source }) =>
  typeof source?.value === "string" ? source.value.replace(/^~/, "") : null;

const componentName = (source) => {
  if (source === "@mui/material/Dialog") return "default";
  if (source === "@mui/material") return "Dialog";
  return null;
};

// Style opt-outs don't apply to this rule. Match component bindings, not the
// whole declaration: a value import can share a declaration with a type import.
const exposesComponent = (spec, name) => {
  if (spec.importKind === "type" || spec.exportKind === "type") return false;
  if (spec.type === "ImportNamespaceSpecifier") return true;
  if (spec.type === "ImportDefaultSpecifier") return name === "default";
  const binding = spec.imported ?? spec.local;
  return (binding.name ?? binding.value) === name;
};

const propertyName = (key, computed) =>
  key.type === "Literal" ? key.value : computed ? undefined : key.name;

// An unknown computed key can also select the component.
const maySelect = (key, computed, name) => {
  const selected = propertyName(key, computed);
  return selected === undefined || selected === name;
};

// As for static namespace imports, passing the whole module on exposes the
// component. A projection of just a named helper does not.
const readsComponent = (context, binding, owner, name) => {
  if (binding.type === "ObjectPattern") {
    return binding.properties.some((p) =>
      p.type === "RestElement" || maySelect(p.key, p.computed, name),
    );
  }
  if (binding.type !== "Identifier") return true;
  const variable = context.sourceCode.getDeclaredVariables(owner).find((v) =>
    v.identifiers.includes(binding),
  );
  return variable?.references.some((ref) => {
    if (!ref.isRead()) return false;
    const member = ref.identifier.parent;
    return (
      member.type !== "MemberExpression" ||
      member.object !== ref.identifier ||
      maySelect(member.property, member.computed, name)
    );
  });
};

const suppliesComponent = (context, node, name) => {
  const value = node.parent.type === "AwaitExpression" ? node.parent : node;
  const use = value.parent;
  if (use.type === "MemberExpression" && use.object === value) {
    if (value.type === "AwaitExpression") {
      return maySelect(use.property, use.computed, name);
    }
    if (propertyName(use.property, use.computed) === "then" && use.parent.type === "CallExpression") {
      const handler = use.parent.arguments[0];
      if (handler?.type === "ArrowFunctionExpression" || handler?.type === "FunctionExpression") {
        return handler.params.length > 0 && readsComponent(context, handler.params[0], handler, name);
      }
    }
  }
  if (value.type === "AwaitExpression" && use.type === "VariableDeclarator") {
    return readsComponent(context, use.id, use, name);
  }
  return use.type !== "ExpressionStatement";
};

module.exports = {
  meta: {
    type: "problem",
    schema: [],
    messages: {
      bare: "[DS] Use ConfirmDialog (confirm or delete), ModalWrapper (a form with submit) or ClosableDialog (any other popup), not a bare MUI Dialog from {{source}}.",
    },
  },
  create(context) {
    const report = (node, source) => context.report({ node, messageId: "bare", data: { source } });
    return {
      "ImportDeclaration, ExportNamedDeclaration"(node) {
        const source = packageSource(node);
        const name = componentName(source);
        if (!name || node.importKind === "type" || node.exportKind === "type") return;
        for (const spec of node.specifiers) {
          if (exposesComponent(spec, name)) report(spec, source);
        }
      },
      ExportAllDeclaration(node) {
        const source = packageSource(node);
        const name = componentName(source);
        // A plain export * omits default; export * as ns exposes ns.default.
        if (name && node.exportKind !== "type" && (name !== "default" || node.exported)) {
          report(node, source);
        }
      },
      // TypeScript's import(...) type queries are TSImportType, not ImportExpression.
      ImportExpression(node) {
        const source = packageSource(node);
        const name = componentName(source);
        if (name && suppliesComponent(context, node, name)) report(node, source);
      },
    };
  },
};
