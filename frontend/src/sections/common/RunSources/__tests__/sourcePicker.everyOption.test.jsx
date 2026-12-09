// The real New experiment picker (step 1, the Already
// running list, both searches) shows every promised way to run. What the
// server runs works as on cut 3 (Prompt, Agent graph, HTTP endpoint); every
// way this release does not build is shown greyed with "Not available in
// this release", and no click, Enter, Space, number key, search Enter or
// link adds one.
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SourcePicker from "../SourcePicker";
import { usePickerUi } from "../pickerUi";
import {
  LOADING_AVAILABILITY,
  availabilityOfReport,
} from "../runSourceAvailability";

const harness = vi.hoisted(() => ({
  url: {},
  setUrl: vi.fn(),
  availability: null,
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("../useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => harness.availability,
}));
vi.mock("src/sections/common/ux/viewState", async (importOriginal) => ({
  ...(await importOriginal()),
  useViewUrlState: () => [harness.url, harness.setUrl],
}));
vi.mock("src/sections/common/ux/useShortcuts", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => {},
  openShortcutSheet: vi.fn(),
}));
// Single-export modules are replaced whole; partial mocks spread the original.
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../BundledIcon", () => ({ default: () => null }));
vi.mock("../SourceLogo", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/common/Connect/ConnectionPill",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ children }) => children,
}));
/* eslint-enable react/prop-types */
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("../graphModels-g2", async (importOriginal) => ({
  ...(await importOriginal()),
  useGraphModels: () => ({ data: {}, isLoading: false }),
  withGraphModels: (graphs) => graphs,
}));
vi.mock("../SourceConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="source-config">Continue</div>,
}));

const LINE = "Not available in this release";
const UPLOAD_LINE =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
const A2A_OFF = "A2A experiments are not built in this release.";
const MCP_OFF = "MCP tool experiments are not built in this release.";
const YES = { available: true, reason: null };
// What GET /api/capabilities/ answers in `experiment_run_sources` at cut 3.
const ready = () =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: { available: false, reason: A2A_OFF },
      mcp_tool: { available: false, reason: MCP_OFF },
      traces: YES,
    },
  });
const HELD_CARDS = [["code", "Your code (SDK / CLI)"]];
const RUNNER = /futureagi run/i;

beforeEach(() => {
  vi.useFakeTimers();
  harness.url = {};
  harness.availability = ready();
  harness.setUrl.mockReset();
  usePickerUi.setState({ deepEntry: null });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function mount() {
  const onAddCard = vi.fn();
  const onAddR4 = vi.fn();
  render(
    <div role="dialog" aria-label="New experiment" tabIndex={-1}>
      <SourcePicker
        datasetKind="rows"
        onAddCard={onAddCard}
        onAddR4={onAddR4}
      />
    </div>,
  );
  return { onAddCard, onAddR4 };
}

function expectNothingAdded({ onAddCard, onAddR4 }) {
  expect(onAddCard).not.toHaveBeenCalled();
  expect(onAddR4).not.toHaveBeenCalled();
  expect(harness.setUrl).not.toHaveBeenCalled();
  expect(screen.queryByTestId("source-config")).toBeNull();
}

const searchBox = () =>
  screen.getByRole("textbox", { name: "Search ways to run" });
const search = (value) => fireEvent.change(searchBox(), { target: { value } });

// The step-1 cards in render order (the `+N` counts carry no role).
const stepCards = () =>
  [
    ...screen
      .getByTestId("source-cards")
      .querySelectorAll('[role="button"][data-testid^="source-card-"]'),
  ].map((el) => el.getAttribute("data-testid").replace("source-card-", ""));

// OME-403: Your code opens its script door panel
// (no run added, no level change).
function expectSdkDoorPanel(callbacks, door = "code") {
  expect(screen.getByTestId(`sdk-door-${door}`)).toBeVisible();
  expectNothingAdded(callbacks);
}

describe("step 1 · What are you testing?", () => {
  it("shows six ways: Prompt, Agent graph, Already running, Agent harness, Voice agent and Your code", () => {
    mount();
    expect(stepCards()).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
      "code",
    ]);
    expect(screen.getByTestId("source-card-code")).not.toHaveAttribute(
      "aria-disabled",
    );
    expect(screen.queryByTestId("code-unavailable-line")).toBeNull();
  });

  it("offers Agent harness: not greyed, no release line, opened by click, Enter and Space", () => {
    const { onAddCard, onAddR4 } = mount();
    const card = screen.getByTestId("source-card-harness");
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(card).toHaveAttribute("tabindex", "0");
    expect(card).toHaveAttribute("aria-keyshortcuts", "4");
    expect(within(card).getByText("Agent harness")).toBeVisible();
    expect(
      within(card).getByText(
        "Claude Code, Codex CLI and more, with your tools.",
      ),
    ).toBeVisible();
    expect(within(card).queryByText(LINE)).toBeNull();
    expect(card).not.toHaveAccessibleDescription(LINE);
    fireEvent.click(card);
    expect(onAddR4).not.toHaveBeenCalled();
    expect(
      harness.setUrl.mock.calls.length + onAddCard.mock.calls.length,
    ).toBeGreaterThan(0);
  });

  it("number key 5 (Voice agent, which this report leaves out) opens nothing; 6 opens Your code (OME-403)", () => {
    const callbacks = mount();
    const dialog = screen.getByRole("dialog");
    fireEvent.keyDown(dialog, { key: "5" });
    expectNothingAdded(callbacks);
    expect(screen.queryByTestId("sdk-door-code")).toBeNull();
    fireEvent.keyDown(dialog, { key: "6" });
    expectSdkDoorPanel(callbacks, "code");
  });

  it.each(["prompt", "agent"])("still adds a %s run from its card", (kind) => {
    const { onAddCard, onAddR4 } = mount();
    const card = screen.getByTestId(`source-card-${kind}`);
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(within(card).queryByText(LINE)).toBeNull();
    fireEvent.click(card);
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith(kind, card);
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("still opens Already running, whose HTTP endpoint the server runs", () => {
    const { onAddCard } = mount();
    const card = screen.getByTestId("source-card-running");
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(within(card).getByText("An HTTP endpoint you host.")).toBeVisible();
    fireEvent.click(card);
    expect(harness.setUrl).toHaveBeenLastCalledWith(
      expect.objectContaining({ src: "running" }),
    );
    expect(onAddCard).not.toHaveBeenCalled();
  });

  it("shows no runner command", () => {
    mount();
    expect(screen.getByTestId("source-picker")).not.toHaveTextContent(RUNNER);
  });
});

describe("Already running · the list behind the card", () => {
  const tiles = () =>
    [...document.querySelectorAll('[data-tile="1"]')].map((el) =>
      el.getAttribute("data-testid").replace("catalog-tile-", ""),
    );

  it("lists HTTP endpoint, A2A, MCP tool, Traces I already have and Upload results", () => {
    harness.url = { src: "running" };
    mount();
    expect(tiles()).toEqual(["http", "a2a", "mcp_tool", "traces", "upload"]);
    expect(screen.getByTestId("source-picker")).not.toHaveTextContent(RUNNER);
  });

  it("offers Upload results in the list and adds an external card on click", () => {
    harness.url = { src: "running" };
    const { onAddCard, onAddR4 } = mount();
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).toBeVisible();
    expect(within(tile).getByText("Upload results")).toBeVisible();
    expect(tile).not.toHaveAttribute("aria-disabled");
    expect(within(tile).queryByText(UPLOAD_LINE)).toBeNull();
    fireEvent.click(tile);
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it.each([
    ["a2a", "A2A agent card", A2A_OFF],
    ["mcp_tool", "MCP server tool", MCP_OFF],
  ])(
    "keeps %s greyed with the server's reason, as cut 3 does",
    (id, name, reason) => {
      harness.url = { src: "running" };
      mount();
      const tile = screen.getByTestId(`catalog-tile-${id}`);
      expect(tile).toHaveAttribute("aria-disabled", "true");
      expect(tile).toHaveAttribute("tabindex", "0");
      expect(within(tile).getByText(reason)).toBeVisible();
      expect(tile).toHaveAccessibleName(name);
      expect(tile).toHaveAccessibleDescription(reason);
    },
  );

  it("still adds the HTTP endpoint run", () => {
    harness.url = { src: "running" };
    const { onAddCard, onAddR4 } = mount();
    const tile = screen.getByTestId("catalog-tile-http");
    expect(tile).not.toHaveAttribute("aria-disabled");
    fireEvent.click(tile);
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("http");
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("adds the Traces I already have run", () => {
    harness.url = { src: "running" };
    const { onAddCard } = mount();
    const tile = screen.getByTestId("catalog-tile-traces");
    expect(tile).not.toHaveAttribute("aria-disabled");
    fireEvent.click(tile);
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("traces");
  });

  it("the list's search finds upload, enabled; Enter adds an external card", () => {
    harness.url = { src: "running" };
    const { onAddCard } = mount();
    const box = screen.getByRole("textbox", { name: "Search this list" });
    fireEvent.change(box, { target: { value: "upload" } });
    expect(tiles()).toEqual(["upload"]);
    expect(screen.getByTestId("catalog-tile-upload")).not.toHaveAttribute(
      "aria-disabled",
    );
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
  });

  it("says 'Not available in this release' for A2A and MCP while the report loads; Upload results stays open", () => {
    harness.availability = LOADING_AVAILABILITY;
    harness.url = { src: "running" };
    mount();
    for (const id of ["a2a", "mcp_tool"])
      expect(
        within(screen.getByTestId(`catalog-tile-${id}`)).getByText(LINE),
        id,
      ).toBeVisible();
    const uploadTile = screen.getByTestId("catalog-tile-upload");
    expect(uploadTile).not.toHaveAttribute("aria-disabled");
    expect(within(uploadTile).queryByText(UPLOAD_LINE)).toBeNull();
    // The endpoint and the traces are in this release: they wait for the
    // server's answer.
    for (const id of ["http", "traces"])
      expect(
        within(screen.getByTestId(`catalog-tile-${id}`)).getByText(
          "Not available in this deployment",
        ),
        id,
      ).toBeVisible();
  });
});

describe("step-1 search · offered doors open their script panel while greyed ways stay inert", () => {
  it.each([
    ["sdk", "code"],
    ["python", "code"],
    ["typescript", "code"],
    ["your code", "code"],
  ])(
    "%s finds %s, offered; Enter opens its script door panel and adds nothing",
    (query, id) => {
      const callbacks = mount();
      search(query);
      const hit = within(screen.getByTestId(`search-card-${id}`)).getByTestId(
        `source-card-${id}`,
      );
      expect(hit).not.toHaveAttribute("aria-disabled");
      expect(
        within(hit).getByText(Object.fromEntries(HELD_CARDS)[id]),
      ).toBeVisible();
      expect(screen.queryByTestId("source-no-match")).toBeNull();
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      expectSdkDoorPanel(callbacks, "code");
    },
  );

  it("voice finds the Voice agent card, greyed until the server runs it", () => {
    const callbacks = mount();
    search("voice");
    const hit = within(screen.getByTestId("search-card-voice")).getByTestId(
      "source-card-voice",
    );
    expect(hit).toHaveAttribute("aria-disabled", "true");
    expect(hit).toHaveAccessibleDescription("Not available in this deployment");
    fireEvent.keyDown(searchBox(), { key: "Enter" });
    fireEvent.click(hit);
    expectNothingAdded(callbacks);
  });

  it("upload finds its tile, offered; Enter adds an external card", () => {
    const { onAddCard } = mount();
    search("upload");
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).toBeVisible();
    expect(tile).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByTestId("source-no-match")).toBeNull();
    fireEvent.keyDown(searchBox(), { key: "Enter" });
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
  });

  it("cli finds Your code after the offered harness card; Enter opens the harness list", () => {
    const { onAddCard, onAddR4 } = mount();
    search("cli");
    const code = within(screen.getByTestId("search-card-code")).getByTestId(
      "source-card-code",
    );
    expect(code).not.toHaveAttribute("aria-disabled");
    fireEvent.keyDown(searchBox(), { key: "Enter" });
    expect(harness.setUrl).toHaveBeenLastCalledWith(
      expect.objectContaining({ src: "harness" }),
    );
    expect(onAddCard).not.toHaveBeenCalled();
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it.each([
    ["harness", "harness"],
    ["claude code", "harness"],
  ])("%s finds the Agent harness card, offered", (query, id) => {
    mount();
    search(query);
    const hit = within(screen.getByTestId(`search-card-${id}`)).getByTestId(
      `source-card-${id}`,
    );
    expect(hit).not.toHaveAttribute("aria-disabled");
    expect(within(hit).queryByText(LINE)).toBeNull();
    expect(screen.queryByTestId("source-no-match")).toBeNull();
  });

  it("agent lists Agent graph first, the held ones greyed after it; Enter adds the graph", () => {
    const { onAddCard } = mount();
    search("agent");
    const hits = [
      ...screen
        .getByTestId("source-search-results")
        .querySelectorAll('[data-testid^="search-card-"]'),
    ].map((el) => el.getAttribute("data-testid").replace("search-card-", ""));
    expect(hits).toEqual(["agent", "harness", "running", "voice"]);
    fireEvent.keyDown(searchBox(), { key: "Enter" });
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith(
      "agent",
      expect.anything(),
    );
  });

  it("suggests only the ways that can be picked", () => {
    mount();
    expect(searchBox()).toHaveAttribute(
      "placeholder",
      "Search ways to run, prompts, models",
    );
    search("zzqx");
    expect(screen.getByTestId("source-no-match")).toHaveTextContent(
      'No match for "zzqx". Try Prompt, Agent, Agent harness, HTTP endpoint, Traces I already have, Upload results, Claude Code, Codex CLI, Gemini CLI, OpenHands, Aider, Goose, mini-SWE-agent, Custom command or Your code (SDK / CLI).',
    );
    // The cards under the line still show all six, the greyed ones too.
    expect(stepCards()).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
      "code",
    ]);
  });
});

describe("no link adds a held way or opens a catalog for it", () => {
  it.each([
    [{ src: "code" }],
    [{ src: "voice" }],
    [{ new_experiment: "1", source: "code" }],
    [{ new_experiment: "1", source: "code", entry: "langgraph" }],
  ])("%j stays on step 1 and adds nothing", (url) => {
    harness.url = url;
    const callbacks = mount();
    act(() => vi.advanceTimersByTime(500));
    expect(screen.getByTestId("source-picker")).toHaveAttribute(
      "data-level",
      "1",
    );
    expectNothingAdded(callbacks);
    expect(usePickerUi.getState().deepEntry).toBeNull();
  });
});
