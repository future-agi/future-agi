import React from "react";
import { screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";

import official from "../__fixtures__/entry-official.json";
import meUser from "../__fixtures__/me-user.json";
import rules from "../__fixtures__/rules.json";
import { asksForCli, pinReadmeCommands } from "../components/ReadmeView";
import HubEntryPage from "../HubEntryPage";
import { startSteps } from "../lib/startSteps";
import { respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8000" }));

const ENTRY = "/omega-hub/v1/entries/future-agi/first-agent";
const CORE = "@omega/core@npm:@future-agi/omega-core@^1";
const START = { node: "22.18", checkout: false, packages: [CORE], run: "node main.mjs" };
const README = [
  "## What it does",
  "",
  "A weather agent.",
  "",
  "## Run it with no key",
  "",
  "```bash",
  "omega hub run first-agent",
  "omega hub run first-agent --live openai:gpt-4o-mini",
  "omega hub check first-agent --record",
  "```",
].join("\n");

function open(start, parts = []) {
  const entry = structuredClone(official);
  Object.assign(entry.latest, { version: "1.0.0", start, readme: README });
  entry.latestVersion = "1.0.0";
  respond([
    ["get", "/api/capabilities/", capabilitiesAnswer({ parts })],
    ["get", ENTRY, entry],
    ["get", `${ENTRY}/versions`, []],
    ["get", `${ENTRY}/remixes`, []],
    ["get", "/omega-hub/v1/rules", rules],
    ["get", "/omega-hub/v1/me", meUser],
    ["get", /^\/omega-hub\/v1\/publishers\//, { ...entry.publisher, entryCount: 3 }],
  ]);
  renderAt(<HubEntryPage />, {
    path: "/dashboard/hub/:publisher/:name/:tab?",
    at: "/dashboard/hub/future-agi/first-agent",
  });
}
const STEPS = [
  "mkdir first-agent && tar -xzf first-agent-1.0.0.tar.gz -C first-agent --strip-components=1 && cd first-agent",
  `npm install --ignore-scripts --no-package-lock "${CORE}"`,
  "node main.mjs",
];

afterEach(() => vi.unstubAllEnvs());

describe("the page says how the downloaded files start", () => {
  it("beside the download: Node, the packages, and the lines", async () => {
    open(START);
    const box = await screen.findByTestId("hub-start");
    expect(box).toHaveTextContent(
      "You need Node.js 22.18 or newer. The second line installs the packages that the files import. Runs without a key.",
    );
    expect(box).toHaveTextContent("On Windows use Git Bash or WSL.");
    for (const line of STEPS)
      expect(within(box).getByTestId("hub-start-steps")).toHaveTextContent(line);
    expect(screen.getByTestId("hub-try")).toContainElement(box);
  });

  it("also beside the command line's own commands", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    open(START, [OMEGA_PART.HUB_CLI]);
    expect(await screen.findByTestId("hub-cli-run")).toBeInTheDocument();
    expect(screen.getByTestId("hub-start-steps")).toHaveTextContent(STEPS[2]);
    expect(screen.queryByTestId("hub-readme-needs-checkout")).toBeNull();
  });

  it("says when the files need a checkout of Omega, and gives no command", async () => {
    open({ node: "22.18", checkout: true, packages: [], run: null });
    expect(await screen.findByTestId("hub-start")).toHaveTextContent(
      "The files start only inside a checkout of Omega, because they use parts of it that npm does not have.",
    );
    expect(screen.queryByTestId("hub-start-steps")).toBeNull();
  });

  it("says nothing for a version that names no command", async () => {
    open(null);
    expect(await screen.findByTestId("hub-try")).toBeInTheDocument();
    expect(screen.queryByTestId("hub-start")).toBeNull();
  });

  it("runs the downloaded files in the README too, and says what is left", async () => {
    open(START);
    expect(await screen.findByTestId("hub-readme-needs-checkout")).toHaveTextContent(
      "Some commands in this README work only inside a checkout of Omega.",
    );
    expect(
      screen.getByText(/OMEGA_LIVE_MODEL=openai:gpt-4o-mini node main.mjs/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/omega hub run first-agent/)).toBeNull();
    expect(screen.getByText(/omega hub check first-agent --record/)).toBeInTheDocument();
  });
});

describe("the lines", () => {
  it("each start only when the one before went well", () => {
    expect(startSteps("first-agent", "1.0.0", START)).toBe(STEPS.join(" &&\n"));
  });

  it("leave the install out when nothing is imported", () => {
    expect(startSteps("a", "1.0.0", { ...START, packages: [] }).split("\n")).toHaveLength(2);
    expect(startSteps("a", "1.0.0", { ...START, packages: [CORE, "tsx"] })).toContain(
      `npm install --ignore-scripts --no-package-lock "${CORE}" tsx`,
    );
    expect(startSteps("a", "1.0.0", { ...START, chromium: true }).split("\n")[2]).toBe(
      "npx playwright install chromium &&",
    );
  });

  it.each([
    ["omega hub run a", "node main.mjs"],
    ["  omega hub run a -- --serve", "  node main.mjs --serve"],
    [
      "omega hub run a --live groq:openai/gpt-oss-20b -- --ask x",
      "OMEGA_LIVE_MODEL=groq:openai/gpt-oss-20b node main.mjs --ask x",
    ],
    ["omega hub run a --env-file .env", "omega hub run a --env-file .env"],
    ["omega hub run a --live $(id)", "omega hub run a --live $(id)"],
    ["omega hub add a", "omega hub add a"],
    ["omega hub run b", "omega hub run b"],
  ])("%s becomes %s", (line, wanted) => {
    expect(pinReadmeCommands(line, { start: "node main.mjs", names: ["a"] })).toBe(wanted);
  });

  it("know a README that asks for the command line", () => {
    expect(asksForCli("text\n$ omega hub check a")).toBe(true);
    expect(asksForCli("The words omega hub in a sentence")).toBe(false);
  });
});
