import { execFileSync, spawnSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterAll, beforeAll, expect, it } from "vitest";

let root: string;
const write = (file: string, text: string) => {
  const path = join(root, "src", file);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${text}\n`);
};
const git = (...args: string[]) => execFileSync("git", args, { cwd: root });
const run = (cmd: string, ...args: string[]) =>
  spawnSync(cmd, args, { cwd: root, encoding: "utf8" });

beforeAll(() => {
  root = mkdtempSync(join(tmpdir(), "ds-lint-"));
  mkdirSync(join(root, "scripts"));
  for (const file of [
    "package.json",
    ".eslintrc.ds.cjs",
    "scripts/lint-ds-changed.mjs",
    "scripts/ds-optouts.mjs",
  ]) {
    copyFileSync(join(process.cwd(), file), join(root, file));
  }
  symlinkSync(
    join(process.cwd(), "scripts/eslint-rules"),
    join(root, "scripts/eslint-rules"),
    "dir",
  );
  symlinkSync(join(process.cwd(), "node_modules"), join(root, "node_modules"));

  const page = [
    'const title = "Preferences for this account";',
    "export default function SettingsPage() {",
    '  return <main aria-label="Settings">{title}</main>;',
    "}",
  ].join("\n");
  const legacy = 'import EmptyLayout from "src/components/EmptyLayout";';
  write("views/Page.jsx", `${legacy}\n${page}`);
  const dialog = 'import { Dialog } from "@mui/material";';
  const fields = [
    "const id = <T>(x: T) => x;",
    'export const fields = [id("displayName"), id("email"), id("timeZone")];',
    "export type Field = (typeof fields)[number];",
  ].join("\n");
  write("views/Fields.ts", `${dialog}\n${fields}`);
  const preview =
    'export const Preview = () => <Dialog open aria-label="Account preferences" />;';
  write("views/Aperçu.stories.tsx", `${dialog}\n${preview}`);
  write("views/Déjà.ts", `${dialog}\nexport const existing = Dialog;`);
  const multiline = (source: string) =>
    `import {\n  Dialog,\n} from "${source}";\nexport const color = "#abc";`;
  write("views/Multiline.ts", multiline("./dialog"));
  const originalAlias = 'import OriginalDialog from "@mui/material/Dialog";';
  write("views/Aliases.ts", originalAlias);
  write("views/Panel.jsx", 'import { Card } from "@mui/material";');
  const editor = (bindings: string) =>
    [
      ["/* eslint-disable", "no-restricted-syntax -- ds: editor theme */"].join(
        " ",
      ),
      `import { ${bindings} } from "@mui/material";`,
      'export const color = "#abc";',
    ].join("\n");
  const editorPath = "sections/evals/components/CodeEditor.jsx";
  write(editorPath, editor("Box"));
  git("init", "--quiet");
  git("config", "core.quotePath", "true");
  git("add", "src");
  git(
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.org",
    "commit",
    "--no-gpg-sign",
    "-qm",
    "base",
  );
  // Only the story was exempt at base, even when renamed without editing it.
  const reformatted = dialog.slice(0, -1);
  git("mv", "src/views/Fields.ts", "src/views/Fields.tsx");
  write("views/Fields.tsx", `${reformatted}\n${fields.replace("<T>", "<T,>")}`);
  git("mv", "src/views/Aperçu.stories.tsx", "src/views/Aperçu.tsx");
  git("mv", "src/views/Déjà.ts", "src/views/Archivé.ts");
  write("views/Couleur-écran.ts", 'export const color = "#abc";');
  // The import source changes, but the specifier and color lines do not.
  write("views/Multiline.ts", multiline("@mui/material"));
  write(
    "views/Aliases.ts",
    `import NewDialog from "@mui/material/Dialog";\n${originalAlias}`,
  );

  write(editorPath, editor("Box, Dialog"));
  write("views/Panel.jsx", 'import { CardHeader } from "@mui/material";');

  // A conversion that reformats an old import and introduces a new one.
  git("mv", "src/views/Page.jsx", "src/views/Page.tsx");
  write(
    "views/Page.tsx",
    `${legacy.slice(0, -1)}\n${dialog}\n${page}\nexport type Open = boolean;`,
  );
  write(
    "views/Other.jsx",
    `import Dialog from "@mui/material/Dialog";\n${legacy}`,
  );
  write(
    "views/MixedType.ts",
    'import { Button, type Dialog } from "@mui/material";',
  );
  write(
    "views/MixedValue.ts",
    'import { Button, Dialog } from "@mui/material";',
  );
  write(
    "views/Preferences.tsx",
    [
      'import type { Dialog as BarrelDialog } from "@mui/material";',
      'import type { default as Dialog, DialogProps } from "@mui/material/Dialog";',
      'import { dialogClasses } from "@mui/material/Dialog";',
      'import { ClosableDialog } from "src/components/custom-dialog";',
      "export type DialogComponent = typeof Dialog | typeof BarrelDialog;",
      "export const Preferences = (props: DialogProps) =>",
      "  <ClosableDialog {...props} className={dialogClasses.root} />;",
    ].join("\n"),
  );
  write(
    "views/Exports.ts",
    [
      'export * from "@mui/material/Dialog";',
      'export { default as Dialog } from "@mui/material/Dialog";',
      'export * as dialogModule from "@mui/material/Dialog";',
      'export * from "@mui/material";',
    ].join("\n"),
  );
  write(
    "views/PackageAlias.tsx",
    [
      'import { lazy } from "react";',
      'import DirectDialog from "~@mui/material/Dialog";',
      'import { Dialog as BarrelDialog } from "~@mui/material";',
      'import { dialogClasses } from "~@mui/material/Dialog";',
      'export type { DialogProps } from "~@mui/material/Dialog";',
      'export const Lazy = lazy(() => import("~@mui/material/Dialog"));',
    ].join("\n"),
  );
  write(
    "views/LazyDialog.tsx",
    [
      'import { lazy } from "react";',
      'export const Popup = lazy(() => import("@mui/material/Dialog"));',
      'export const Named = lazy(() => import("@mui/material").then(m => ({ default: m.Dialog })));',
      'export async function load() { const { default: Dialog } = await import("@mui/material/Dialog"); return Dialog; }',
    ].join("\n"),
  );
  write(
    "views/DialogHelpers.ts",
    [
      'export type Props = import("@mui/material/Dialog").DialogProps;',
      'export type Component = typeof import("@mui/material").Dialog;',
      'export const classes = import("@mui/material/Dialog").then(({ dialogClasses }) => dialogClasses);',
      'export const button = import("@mui/material").then(m => m.Button);',
      'export async function root() { const mod = await import("@mui/material/Dialog"); return mod.dialogClasses.root; }',
    ].join("\n"),
  );
  const optout = [
    "// eslint-disable-next-line",
    "no-restricted-syntax -- ds: brand",
  ].join(" ");
  const brand = `${optout}\nexport const brand: string = "#abc";`;
  write("views/colors.ts", `${brand}\nexport const invalid: string = "#def";`);
  write("components/custom-dialog/Wrapper.tsx", `${dialog}\n${brand}`);
  git("add", "src");
});

afterAll(() => rmSync(root, { recursive: true, force: true }));

it("reports new restricted imports but not ones already linted before a rename", () => {
  const { status, stdout, stderr } = run(
    process.execPath,
    "scripts/lint-ds-changed.mjs",
    "--base",
    "HEAD",
  );
  expect(status, stderr).toBe(1);
  expect(stdout).toMatch(/Page\.tsx:.*error.*bare MUI Dialog/);
  expect(stdout).toMatch(/Other\.jsx:.*error.*bare MUI Dialog/);
  expect(stdout).not.toContain("Fields.tsx:");
  expect(stdout).toMatch(/Aperçu\.tsx:.*error.*bare MUI Dialog/);
  expect(stdout).not.toContain("Archivé.ts:");
  expect(stdout).toMatch(/Couleur-écran\.ts:1:.*error.*Hex colour/);
  expect(stdout).toMatch(/colors\.ts:.*error.*\[DS\] Hex colour/);
  expect(stdout).toMatch(/Other\.jsx:.*warning.*EmptyLayout/);
  expect(stdout).not.toContain("MixedType.ts:");
  expect(stdout).toMatch(/MixedValue\.ts:.*error.*bare MUI Dialog/);
  expect(stdout).toMatch(/Multiline\.ts:2:.*error.*bare MUI Dialog/);
  expect(stdout).not.toMatch(/Multiline\.ts:.*Hex colour/);
  expect(stdout).toMatch(/Aliases\.ts:1:.*error.*bare MUI Dialog/);
  expect(stdout).not.toContain("Aliases.ts:2:");
  expect(stdout).toMatch(/CodeEditor\.jsx:2:.*error.*bare MUI Dialog/);
  expect(stdout).not.toContain("Exports.ts:1:");
  for (const line of [2, 3, 4]) {
    expect(stdout).toMatch(
      new RegExp(`Exports\\.ts:${line}:.*error.*bare MUI Dialog`),
    );
  }
  expect(stdout).toMatch(/Panel\.jsx:1:.*error.*instead of CardHeader/);
  for (const line of [2, 3, 4]) {
    expect(stdout).toMatch(
      new RegExp(`LazyDialog\\.tsx:${line}:.*error.*bare MUI Dialog`),
    );
  }
  expect(stdout).not.toContain("DialogHelpers.ts:");
  for (const line of [2, 3, 6]) {
    expect(stdout).toMatch(
      new RegExp(`PackageAlias\\.tsx:${line}:.*error.*bare MUI Dialog`),
    );
  }
  expect(stdout).toContain("19 design-system error(s) and 1 warning(s)");
});

it("includes typed source files in the full design-system lint", () => {
  const { status, stdout, stderr } = run(
    "npm",
    "run",
    "--silent",
    "lint:ds",
    "--",
    "--format=json",
  );
  expect(status, stderr).toBe(1);
  const reports: { filePath: string; messages: { message: string }[] }[] =
    JSON.parse(stdout);
  const messages = (file: string) =>
    reports.find((r) => r.filePath.endsWith(join("src", file)))?.messages;
  const bareDialog = expect.objectContaining({
    severity: 2,
    message: expect.stringContaining("bare MUI Dialog"),
  });
  expect(stdout).not.toContain("Parsing error");
  expect(messages("views/Page.tsx")).toContainEqual(bareDialog);
  expect(messages("views/colors.ts")).toContainEqual(
    expect.objectContaining({ message: expect.stringContaining("Hex colour") }),
  );
  expect(messages("components/custom-dialog/Wrapper.tsx")).toEqual([]);
  expect(messages("views/Preferences.tsx")).toEqual([]);
  expect(messages("views/MixedType.ts")).toEqual([]);
  expect(messages("views/MixedValue.ts")).toEqual([bareDialog]);
  expect(messages("views/LazyDialog.tsx")).toEqual([
    bareDialog,
    bareDialog,
    bareDialog,
  ]);
  expect(messages("views/DialogHelpers.ts")).toEqual([]);
  expect(messages("views/PackageAlias.tsx")).toEqual([
    bareDialog,
    bareDialog,
    bareDialog,
  ]);
  expect(messages("sections/evals/components/CodeEditor.jsx")).toEqual([
    bareDialog,
  ]);
});

it("counts TS and TSX opt-outs against the same budget", () => {
  const { status, stdout, stderr } = run(
    process.execPath,
    "scripts/ds-optouts.mjs",
  );
  expect(status, stderr).toBe(0);
  expect(stdout).toContain("2 opt-out(s)");
});

it("rejects inline Dialog rule configuration outside shared wrappers", () => {
  const screens = {
    "views/Off.tsx": 'ds-no-bare-dialog: "off"',
    "views/Zero.tsx": "ds-no-bare-dialog: 0",
    "views/Warn.tsx": 'ds-no-bare-dialog: "warn"',
    "views/Array.tsx": '\n  "ds-no-bare-dialog": ["warn"]',
  };
  const wrapper = "components/custom-dialog/Inline.tsx";
  const files = { ...screens, [wrapper]: screens["views/Off.tsx"] };
  try {
    for (const [file, config] of Object.entries(files)) {
      write(
        file,
        `/* eslint ${config} */\nimport Dialog from "@mui/material/Dialog";`,
      );
    }
    const { status, stdout, stderr } = run(
      process.execPath,
      "scripts/ds-optouts.mjs",
    );
    expect(status, stderr).toBe(1);
    for (const file of Object.keys(screens)) {
      expect(stdout).toContain(
        `src/${file}:1  cannot configure ds-no-bare-dialog`,
      );
    }
    expect(stdout).not.toContain(wrapper);
    expect(stdout).toContain("2 opt-out(s), limit 81, 4 problem(s)");
  } finally {
    for (const file of Object.keys(files))
      rmSync(join(root, "src", file), { force: true });
  }
});

it("rejects Dialog disables outside shared wrappers, even in colour exceptions", () => {
  const rule = "ds-no-bare-dialog";
  const dialog = 'import Dialog from "@mui/material/Dialog";';
  const files = {
    "views/Disabled.tsx": `/* eslint-disable ${rule} */\n${dialog}`,
    "views/Blanket.jsx": `// eslint-disable-next-line\n${dialog}`,
    "sections/project/TagEditor.jsx": `/* eslint-disable no-restricted-syntax,\n  ${rule} -- ds: brand */\n${dialog}`,
    "components/ModalWrapper/Shared.jsx": `/* eslint-disable ${rule} */\n${dialog}`,
  };
  try {
    for (const [file, text] of Object.entries(files)) write(file, text);
    const { status, stdout, stderr } = run(
      process.execPath,
      "scripts/ds-optouts.mjs",
    );
    expect(status, stderr).toBe(1);
    for (const file of [
      "views/Disabled.tsx",
      "views/Blanket.jsx",
      "sections/project/TagEditor.jsx",
    ]) {
      expect(stdout).toContain(`src/${file}:1  cannot disable ${rule}`);
    }
    expect(stdout).toContain("2 opt-out(s), limit 81, 3 problem(s)");
  } finally {
    for (const file of Object.keys(files))
      rmSync(join(root, "src", file), { force: true });
  }
});
