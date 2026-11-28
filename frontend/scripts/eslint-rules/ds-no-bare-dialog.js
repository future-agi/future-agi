// Match the component binding: a value import such as Button can share a
// declaration with a type-only Dialog. Style opt-outs don't apply to this rule.
const dialogSelector = (source, name) => {
  const from = `[source.value='${source}']`;
  const imports = `ImportDeclaration${from}[importKind!='type']`;
  const exports = `ExportNamedDeclaration${from}[exportKind!='type']`;
  const named = (field) =>
    `:matches([${field}.name='${name}'], [${field}.value='${name}'])`;
  // A plain export * omits default; export * as ns exposes ns.default.
  const star = `ExportAllDeclaration${from}[exportKind!='type']`;
  const selectors = [
    `${imports} > ImportSpecifier[importKind!='type']${named("imported")}`,
    `${imports} > ImportNamespaceSpecifier`,
    `${exports} > ExportSpecifier[exportKind!='type']${named("local")}`,
    name === "default" ? `${star}[exported]` : star,
  ];
  if (name === "default") selectors.push(`${imports} > ImportDefaultSpecifier`);
  return selectors.join(", ");
};

const componentName = (source) => {
  if (source === "@mui/material/Dialog") return "default";
  if (source === "@mui/material") return "Dialog";
  return null;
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
    const restrict = (source, name) => ({
      [dialogSelector(source, name)]: (node) =>
        context.report({ node, messageId: "bare", data: { source } }),
    });
    return {
      ...restrict("@mui/material", "Dialog"),
      ...restrict("@mui/material/Dialog", "default"),
      // TypeScript's import(...) type queries are TSImportType, not ImportExpression.
      ImportExpression(node) {
        const source = node.source.value;
        const name = componentName(source);
        if (name && suppliesComponent(context, node, name)) {
          context.report({ node, messageId: "bare", data: { source } });
        }
      },
    };
  },
};
