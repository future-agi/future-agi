import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "@babel/parser";
import traverseModule from "@babel/traverse";
import { describe, expect, it } from "vitest";

const traverse =
  typeof traverseModule === "function"
    ? traverseModule
    : typeof traverseModule?.default === "function"
      ? traverseModule.default
      : traverseModule?.default?.default;

const BUTTON_COMPONENTS = new Set(["Button", "LoadingButton"]);
const COLOR_KEYS = new Set(["color", "backgroundColor", "bgcolor"]);
const HARDCODED_CONTRAST_OVERRIDES = [
  "common.white",
  "white.50",
  "#fff",
  "#ffffff",
  "white",
  "primary.main",
];

function getJsxAttr(openingEl, attrName) {
  return openingEl.attributes.find(
    (attr) => attr.type === "JSXAttribute" && attr.name?.name === attrName,
  );
}

function isContainedVariant(openingEl) {
  const variantAttr = getJsxAttr(openingEl, "variant");
  if (!variantAttr?.value) return false;
  if (variantAttr.value.type === "StringLiteral") {
    return variantAttr.value.value === "contained";
  }
  if (
    variantAttr.value.type === "JSXExpressionContainer" &&
    variantAttr.value.expression?.type === "StringLiteral"
  ) {
    return variantAttr.value.expression.value === "contained";
  }
  return false;
}

function propKeyName(prop) {
  if (!prop) return null;
  if (prop.key?.type === "Identifier") return prop.key.name;
  if (prop.key?.type === "StringLiteral") return prop.key.value;
  return null;
}

function collectSxColorViolations(node, rel, out, inDisabled = false) {
  if (!node) return;
  if (node.type === "ArrowFunctionExpression" || node.type === "FunctionExpression") {
    collectSxColorViolations(node.body, rel, out, inDisabled);
    return;
  }
  if (node.type === "ArrayExpression") {
    for (const el of node.elements) {
      collectSxColorViolations(el, rel, out, inDisabled);
    }
    return;
  }
  if (node.type !== "ObjectExpression") return;

  for (const prop of node.properties) {
    if (prop.type !== "ObjectProperty") continue;
    const key = propKeyName(prop);
    if (!key) continue;

    if (key.includes("disabled") || key.includes("Mui-disabled")) {
      collectSxColorViolations(prop.value, rel, out, true);
      continue;
    }

    if (key === "color" || (inDisabled && COLOR_KEYS.has(key))) {
      const line = prop.loc?.start?.line || 1;
      out.push(`${rel}:${line}: contained Button/LoadingButton must not override ${key} in sx`);
      continue;
    }

    if (prop.value?.type === "ObjectExpression") {
      collectSxColorViolations(prop.value, rel, out, inDisabled);
    } else if (
      prop.value?.type === "StringLiteral" &&
      COLOR_KEYS.has(key) &&
      HARDCODED_CONTRAST_OVERRIDES.some((tok) =>
        prop.value.value.toLowerCase().includes(tok),
      )
    ) {
      const line = prop.loc?.start?.line || 1;
      out.push(`${rel}:${line}: contained Button/LoadingButton must not hardcode ${key}="${prop.value.value}"`);
    }
  }
}

function findContainedButtonColorOverrides(source, rel = "<fixture>") {
  const ast = parse(source, {
    sourceType: "module",
    plugins: ["jsx", "typescript"],
  });
  const violations = [];

  traverse(ast, {
    JSXOpeningElement(nodePath) {
      const nameNode = nodePath.node.name;
      const componentName = nameNode?.type === "JSXIdentifier" ? nameNode.name : null;
      if (!componentName || !BUTTON_COMPONENTS.has(componentName)) return;
      if (!isContainedVariant(nodePath.node)) return;

      const sxAttr = getJsxAttr(nodePath.node, "sx");
      if (!sxAttr || sxAttr.value?.type !== "JSXExpressionContainer") return;
      collectSxColorViolations(sxAttr.value.expression, rel, violations, false);
    },
  });

  return violations;
}

describe("contained Button/LoadingButton contrast guard (OME-1750)", () => {
  it("fails when a contained Button sets its own text color in sx", () => {
    const bad = `
      export const Demo = () => (
        <Button variant="contained" color="primary" sx={{ color: "common.white" }}>
          Save
        </Button>
      );
    `;
    const violations = findContainedButtonColorOverrides(bad, "fixture/bad-button.jsx");
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain("must not override color in sx");
  });

  it("fails when a contained LoadingButton overrides disabled colors in sx", () => {
    const badDisabled = `
      export const Demo = ({ theme }) => (
        <LoadingButton
          variant="contained"
          color="primary"
          sx={{
            "&:disabled": {
              color: "common.white",
              backgroundColor: \`\${theme.palette.primary.main}66\`,
            },
          }}
        >
          Create dataset
        </LoadingButton>
      );
    `;
    const violations = findContainedButtonColorOverrides(
      badDisabled,
      "fixture/bad-disabled.jsx",
    );
    expect(violations.length).toBeGreaterThanOrEqual(2);
  });

  it("allows contained buttons that rely on theme contrastText tokens", () => {
    const good = `
      export const Demo = () => (
        <LoadingButton variant="contained" color="primary" sx={{ minWidth: "90px" }}>
          Save
        </LoadingButton>
      );
    `;
    expect(findContainedButtonColorOverrides(good, "fixture/good.jsx")).toEqual([]);
  });

  it("confirms all fixed primary action surfaces have zero contained color overrides", () => {
    const currentDir = path.dirname(fileURLToPath(import.meta.url));
    const frontendRoot = path.resolve(currentDir, "..", "..", "..");
    const guardedFiles = [
      "src/sections/develop-detail/DevelopBarRightSection/CompareDataRightSection.jsx",
      "src/sections/develop/AddDatasetDrawer/ManuallyCreateDataset.jsx",
      "src/sections/project/RightSection/ProjectRightSection.jsx",
      "src/sections/projects/MonitorsView/DuplicateMonitor.jsx",
    ];
    for (const rel of guardedFiles) {
      const full = path.join(frontendRoot, rel);
      const source = fs.readFileSync(full, "utf8");
      expect(findContainedButtonColorOverrides(source, rel)).toEqual([]);
    }
  });
});
