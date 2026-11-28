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
    };
  },
};
