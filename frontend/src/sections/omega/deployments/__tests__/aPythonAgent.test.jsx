import React from "react";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { bundleFolder, gzip, readBundleArchive } from "../lib/bundle";
import { writeTar } from "../lib/tar";
import { fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
beforeEach(() =>
  Object.assign(session, { state: "ready", code: null, message: null }),
);

const LAUNCHER =
  "/srv/omega/node_modules/@omega/studio-adapter-bridge/dist/runtimes.js";
const project = (rest) =>
  JSON.stringify({ name: "desk", entries: [], ...rest });
const bridge = (...command) => ({ bridge: { command, env: [] } });
// The project of Omega's own guide for a Python agent, without its build key.
const GUIDE = {
  "omega.studio.json": project(bridge("node", LAUNCHER, "agent:answer")),
  "agent.py": "def answer(request):\n    return 'hello'\n",
};
const ENTRY = { id: "order", kind: "agent", module: "./a.ts", export: "a" };

/** Files as a folder picker hands them over. */
const picked = (files) =>
  Object.entries(files).map(([path, text]) => {
    const file = new File([text], path.split("/").pop());
    Object.defineProperty(file, "webkitRelativePath", {
      value: `desk/${path}`,
    });
    return file;
  });
const packed = async (files) => {
  const encoder = new TextEncoder();
  const tar = writeTar(
    Object.entries(files)
      .sort(([a], [b]) => (a < b ? -1 : 1))
      .map(([path, text]) => ({
        path,
        data: encoder.encode(text),
        executable: false,
      })),
  );
  return new File([await gzip(tar)], "desk.tar.gz");
};

describe("a project whose agent is started with Python is known by its files", () => {
  const python = async (studio, files = {}) =>
    (await bundleFolder(picked({ "omega.studio.json": studio, ...files })))
      .python;
  const graphs = (path) =>
    JSON.stringify({ graphs: { agent: { path: `${path}:graph` } } });
  const OLD = { "langgraph.json": graphs("./agent.py"), "agent.py": "" };
  const foreign = (path) => ({
    foreignSources: [{ format: "langgraph", path }],
  });

  it.each([
    ["Omega's guide", GUIDE["omega.studio.json"]],
    ["python3 itself", project(bridge("python3", "server.py"))],
    [
      "the launcher's short name",
      project(bridge("omega-bridge-python", "a:b")),
    ],
    ["a Python graph", project(foreign("./langgraph.json")), OLD],
    [
      "a Python graph by its module",
      project(foreign("langgraph.json")),
      { "langgraph.json": graphs("desk.agent"), "desk/agent.py": "" },
    ],
  ])("%s", async (_name, studio, files) => {
    expect(await python(studio, files)).toBe(true);
  });

  it.each([
    ["entries in TypeScript", project({ entries: [ENTRY] })],
    ["a server in Node", project(bridge("node", "server.mjs"))],
    ["a program of its own", project(bridge("./bin/agent"))],
    [
      "a Python that it brings",
      GUIDE["omega.studio.json"],
      { ".venv/bin/python": "" },
    ],
    [
      "a Python that its folder brings",
      project({
        bridge: { command: ["node", LAUNCHER, "a:b"], cwd: "./agent" },
      }),
      { "agent/.venv/bin/python": "" },
    ],
    [
      "an image of its own",
      project({ bridge: { command: ["python3"], image: "x@sha256:1" } }),
    ],
    [
      "a sign-in in Python, whose Python may be named elsewhere",
      project({ entries: [ENTRY], auth: { path: "./auth.py:check" } }),
      { "auth.py": "" },
    ],
    [
      "graphs in TypeScript",
      project(foreign("./langgraph.json")),
      { "langgraph.json": graphs("./agent.ts"), "agent.ts": "" },
    ],
    ["graphs that are not there", project(foreign("./langgraph.json"))],
    [
      "entries beside a description of its old Python graphs",
      project({ entries: [ENTRY], ...foreign("./langgraph.json") }),
      OLD,
    ],
    [
      "a server in Node beside such a description",
      project({
        ...bridge("node", "server.mjs"),
        ...foreign("./langgraph.json"),
      }),
      OLD,
    ],
    [
      "graphs of a file that is not its own langgraph.json",
      project(foreign("./old/langgraph.json")),
      { ...OLD, "old/langgraph.json": graphs("./agent.py") },
    ],
    [
      "graphs in two languages",
      project(foreign("./langgraph.json")),
      {
        "langgraph.json": JSON.stringify({
          graphs: { a: "./agent.py:graph", b: "./b.ts:graph" },
        }),
        "agent.py": "",
        "b.ts": "",
      },
    ],
  ])("not %s", async (_name, studio, files) => {
    expect(await python(studio, files)).toBe(false);
  });
});

describe("a project that needs no entry of its own", () => {
  it("is taken from a folder and from an archive, as the server takes it", async () => {
    for (const bundle of [
      await bundleFolder(picked(GUIDE)),
      await readBundleArchive(await packed(GUIDE)),
    ])
      expect(bundle).toMatchObject({
        python: true,
        manifest: {
          name: "desk",
          entries: [],
          runs: `Started with: node ${LAUNCHER} agent:answer`,
        },
      });
  });

  it.each([
    ["no command", {}],
    ["an empty command", bridge()],
    ["no graphs", { foreignSources: [] }],
  ])("is still refused with %s", async (_name, rest) => {
    await expect(
      bundleFolder(picked({ "omega.studio.json": project(rest) })),
    ).rejects.toThrow("omega.studio.json lists no entries.");
  });
});

describe("the page of a new deployment", () => {
  /** The page on a server that says `limits`, with this folder chosen. */
  async function choose(files, limits) {
    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({
        list: vi.fn(async () => []),
        limits: vi.fn(async () => limits),
      }),
      route: "/dashboard/deployments/new",
    });
    await userEvent.upload(
      await screen.findByTestId("folder-input"),
      picked(files),
    );
    return screen.findByTestId("bundle-summary");
  }
  const WARNED =
    "This project's agent is started with Python, and agents on this server have only Node.js. A deploy of it will be refused, unless the project brings its own Python, for example in .venv.";

  it("says at once that a Python agent cannot run here, before anything is filled in", async () => {
    const summary = await choose(GUIDE, {
      hasPython: false,
      installsPackages: false,
    });
    expect(screen.getByTestId("source-needs-python")).toHaveTextContent(WARNED);
    expect(screen.getByTestId("no-python-note")).toHaveTextContent(
      "Agents here run on Node.js: a project whose agent is started with Python cannot be deployed here, unless it brings its own Python.",
    );
    expect(summary).toHaveTextContent(
      `Started with: node ${LAUNCHER} agent:answer`,
    );
    expect(summary).not.toHaveTextContent("0 entries");
  });

  it.each([
    ["has Python", { hasPython: true }, GUIDE],
    ["does not say it, as an older one", {}, GUIDE],
    [
      "has none, for an agent in Node",
      { hasPython: false },
      { "omega.studio.json": project({ entries: [ENTRY] }) },
    ],
  ])("warns of nothing where the server %s", async (_name, limits, files) => {
    await choose(files, limits);
    expect(screen.queryByTestId("source-needs-python")).toBeNull();
  });

  it("says that build steps are not run, and leaves Python to a build that does run them", async () => {
    const files = {
      ...GUIDE,
      "omega.studio.json": project({
        ...bridge("node", LAUNCHER, "agent:answer"),
        build: { systemPackages: ["python3"] },
      }),
    };
    await choose(files, { hasPython: false, installsPackages: false });
    expect(screen.getByTestId("source-needs-build-steps")).toHaveTextContent(
      "build.systemPackages in omega.studio.json",
    );
    expect(screen.getByTestId("source-needs-python")).toBeVisible();
  });

  it("says it about the build steps of any project that is picked", async () => {
    await choose(
      {
        "omega.studio.json": project({
          entries: [ENTRY],
          build: { command: ["npm", "run", "build"] },
        }),
      },
      { installsPackages: false },
    );
    expect(screen.getByTestId("source-needs-build-steps")).toHaveTextContent(
      "This server runs no build steps of a project, and this one asks for build.command in omega.studio.json. A deploy of it will be refused.",
    );
  });

  it("does not warn where a build step may add Python", async () => {
    await choose(
      {
        ...GUIDE,
        "omega.studio.json": project({
          ...bridge("python3", "server.py"),
          build: { systemPackages: ["python3"] },
        }),
      },
      { hasPython: false, installsPackages: true },
    );
    expect(screen.queryByTestId("source-needs-python")).toBeNull();
    expect(screen.queryByTestId("source-needs-build-steps")).toBeNull();
  });

  it("answers the same to a pasted project file", async () => {
    await choose(GUIDE, { hasPython: false, installsPackages: false });
    const box = screen.getByTestId("any-agent-detect-input");
    await userEvent.click(box);
    await userEvent.paste(GUIDE["omega.studio.json"]);
    expect(
      await screen.findByTestId("any-agent-detect-evidence"),
    ).toHaveTextContent(WARNED.slice(0, -1));
    await userEvent.clear(box);
    await userEvent.paste(project({ entries: [ENTRY] }));
    expect(
      await screen.findByTestId("any-agent-detect-evidence"),
    ).toHaveTextContent("This is an Omega project file.");
  });
});
