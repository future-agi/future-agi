// The Studio e2e starts the real omega dev, and no workflow runs it. What it
// takes from omega dev is checked here: the printed links and the layout of
// the project's packages.
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

const require = createRequire(import.meta.url);
const { linkProjectModules, printedLinks } = require("../e2e/omega-dev.cjs");

const URL = "http://127.0.0.1:37737";
const KEY = "studioTestKey-0123456789_abcdefghijklmnopqr";
const FUTURE_AGI = "http://localhost:3051/dashboard/studio";
// Lines of omega dev 1.14.2, written into a pipe.
const STARTING = `Omega Studio · running on this machine · Ctrl-C stops it
Open ${URL}/
  The key is left out because this output is not a terminal; it is in .omega/studio.key, readable only by you.
  To print a working link with the key, run this in the project: echo "${URL}/#t=$(cat .omega/studio.key)"
`;
const FRAMED = `Open in Future AGI: ${FUTURE_AGI}#connect=${URL}&t=<key>
`;
const READY = `Entries: router (1 of 1 ready)
Runs are kept in /project/.omega/studio/studio.sqlite (this machine only)
`;

let project;

beforeEach(() => {
  project = fs.realpathSync(
    fs.mkdtempSync(path.join(os.tmpdir(), "studio-e2e-helper-")),
  );
  fs.mkdirSync(path.join(project, ".omega"));
  fs.writeFileSync(path.join(project, ".omega", "studio.key"), `${KEY}\n`);
});

afterEach(() => {
  fs.rmSync(project, { recursive: true, force: true });
});

describe("the links that omega dev printed", () => {
  it("get the key of the project's key file back", () => {
    expect(printedLinks(STARTING + FRAMED + READY, project)).toEqual({
      url: URL,
      port: 37737,
      token: KEY,
      localLink: `${URL}/#t=${KEY}`,
      futureAgiLink: `${FUTURE_AGI}#connect=${URL}&t=${KEY}`,
    });
  });

  it("have none for Future AGI when omega dev printed none", () => {
    expect(printedLinks(STARTING + READY, project).futureAgiLink).toBeNull();
  });

  it("are read from an omega dev that still prints the key", () => {
    const out = `Open ${URL}/#t=${KEY}\n${FRAMED.replace("<key>", KEY)}${READY}`;
    expect(printedLinks(out, project)).toMatchObject({
      localLink: `${URL}/#t=${KEY}`,
      futureAgiLink: `${FUTURE_AGI}#connect=${URL}&t=${KEY}`,
    });
  });

  it("are not there before omega dev has printed all its lines", () => {
    expect(printedLinks("", project)).toBeNull();
    expect(printedLinks(STARTING + FRAMED, project)).toBeNull();
  });
});

it("the project's packages are links in real directories", () => {
  const omega = path.join(project, "omega");
  const store = (name) => {
    const dir = path.join(omega, "store", name);
    fs.mkdirSync(dir, { recursive: true });
    return dir;
  };
  const from = path.join(omega, "node_modules");
  fs.mkdirSync(path.join(from, "@omega"), { recursive: true });
  fs.mkdirSync(path.join(from, ".bin"));
  fs.symlinkSync(store("core"), path.join(from, "@omega", "core"), "dir");
  fs.symlinkSync(store("pg"), path.join(from, "pg"), "dir");

  linkProjectModules(project, from);

  const modules = path.join(project, "node_modules");
  for (const dir of [modules, path.join(modules, "@omega")]) {
    expect(fs.lstatSync(dir).isDirectory()).toBe(true);
  }
  expect(fs.readdirSync(modules).sort()).toEqual(["@omega", "pg"]);
  expect(fs.readlinkSync(path.join(modules, "@omega", "core"))).toBe(
    path.join(omega, "store", "core"),
  );
  expect(fs.readlinkSync(path.join(modules, "pg"))).toBe(
    path.join(omega, "store", "pg"),
  );
});
