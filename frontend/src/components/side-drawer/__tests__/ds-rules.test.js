/* eslint-env node */
import path from "node:path";
import { describe, expect, it } from "vitest";
import { ESLint } from "eslint";

const FRONTEND_ROOT = path.resolve(process.cwd());

const eslint = new ESLint({
  cwd: FRONTEND_ROOT,
  useEslintrc: false,
  rulePaths: [path.join(FRONTEND_ROOT, "scripts/eslint-rules")],
  overrideConfigFile: path.join(FRONTEND_ROOT, ".eslintrc.ds.cjs"),
});

async function lintSnippet(code, filePath = "src/sections/demo/Sample.jsx") {
  const [result] = await eslint.lintText(code, {
    filePath: path.join(FRONTEND_ROOT, filePath),
  });
  return result.messages;
}

describe("DS ESLint rules for drawers, fractional/rem font sizes, and filled toggle buttons (OME-1755 & OME-1761)", () => {
  it("flags bare right-anchored MUI <Drawer anchor='right'> outside shared wrappers", async () => {
    const msgs = await lintSnippet(`
      import { Drawer } from "@mui/material";
      export function BadDrawer() {
        return <Drawer anchor="right" open>Body</Drawer>;
      }
    `);
    expect(msgs.some((m) => m.ruleId === "ds-no-bare-right-drawer")).toBe(true);
  });

  it("allows shared SideDrawer and left-anchored navigation Drawer", async () => {
    const sideMsgs = await lintSnippet(`
      import SideDrawer from "src/components/side-drawer";
      export function GoodDrawer() {
        return <SideDrawer size="md" open>Body</SideDrawer>;
      }
    `);
    expect(sideMsgs.some((m) => m.ruleId === "ds-no-bare-right-drawer")).toBe(
      false,
    );

    const leftMsgs = await lintSnippet(`
      import { Drawer } from "@mui/material";
      export function NavDrawer() {
        return <Drawer anchor="left" open>Nav</Drawer>;
      }
    `);
    expect(leftMsgs.some((m) => m.ruleId === "ds-no-bare-right-drawer")).toBe(
      false,
    );
  });

  it("flags fractional px and off-scale decimal rem font sizes while allowing DS scale values", async () => {
    const badPx = await lintSnippet(`
      import { Typography } from "@mui/material";
      export const A = () => <Typography sx={{ fontSize: "12.5px" }}>Hi</Typography>;
    `);
    expect(
      badPx.some((m) => m.message.includes("Font size off the type scale")),
    ).toBe(true);

    const badNum = await lintSnippet(`
      import { Typography } from "@mui/material";
      export const B = () => <Typography sx={{ fontSize: 13.5 }}>Hi</Typography>;
    `);
    expect(
      badNum.some((m) => m.message.includes("Font size off the type scale")),
    ).toBe(true);

    const badRem = await lintSnippet(`
      import { Typography } from "@mui/material";
      export const C = () => <Typography sx={{ fontSize: "0.7rem" }}>Hi</Typography>;
    `);
    expect(
      badRem.some((m) => m.message.includes("Font size off the type scale")),
    ).toBe(true);

    const goodPx = await lintSnippet(`
      import { Typography } from "@mui/material";
      export const D = () => <Typography sx={{ fontSize: "12px" }}>Hi</Typography>;
    `);
    expect(
      goodPx.some((m) => m.message.includes("Font size off the type scale")),
    ).toBe(false);
  });

  it("flags filled selection toggle buttons while allowing static contained primary actions", async () => {
    const badToggle = await lintSnippet(`
      import { Button } from "@mui/material";
      export const BadToggle = ({ active }) => (
        <Button variant={active ? "contained" : "outlined"}>Option A</Button>
      );
    `);
    expect(
      badToggle.some((m) => m.message.includes("Filled selection toggle")),
    ).toBe(true);

    const goodSave = await lintSnippet(`
      import { Button } from "@mui/material";
      export const GoodAction = () => <Button variant="contained">Save</Button>;
    `);
    expect(
      goodSave.some((m) => m.message.includes("Filled selection toggle")),
    ).toBe(false);
  });
});
