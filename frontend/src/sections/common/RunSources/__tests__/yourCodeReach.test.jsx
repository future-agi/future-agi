// OME-597 / OME-403: on the default build (SDK_RUN_COMMANDS_PUBLISHED = true),
// Your code and Upload results open SdkDoorPanel with the working script flow;
// when the publish switch is turned off, Your code falls back to
// YourCodeRunnerPanel and Upload results stays held (or opens with an RC wheel).
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({ published: undefined }));
vi.mock(
  "src/sections/develop-detail/Experiment/sdkRunner",
  async (importOriginal) => {
    const real = await importOriginal();
    const opts = () =>
      gate.published === undefined ? undefined : { published: gate.published };
    return {
      ...real,
      sdkCommandsAvailable: () => real.sdkCommandsAvailable(opts()),
      sdkInstallInfo: () => real.sdkInstallInfo(opts()),
    };
  },
);

import SourcePicker from "../SourcePicker";
import SourceCards from "../SourceCards";
import CatalogTile from "../CatalogTile";
import { usePickerUi } from "../pickerUi";
import {
  catalogEntry,
  stepCard,
  cardUnavailableReason,
  stepWayNames,
  tileUnavailableReason,
} from "../catalog";
import * as sdkRunner from "src/sections/develop-detail/Experiment/sdkRunner";
import { launchedHowLine } from "src/sections/develop-detail/Experiment/waitingModel";

const harness = vi.hoisted(() => ({ url: {}, setUrl: vi.fn() }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("../useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => undefined,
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

const NOT_PUBLISHED =
  "Run an experiment here in Future AGI, or use the Your code script below. It needs Python 3 and the packages in its install line and uploads the results itself.";
const UPLOAD_NEEDS_CLI =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
const DOCS_URL =
  "https://github.com/future-agi/future-agi/blob/main/docs/experiments/your-code.md";
const DOCS_TEXT = "How Your code works";
const RUNNER_LINE =
  "Your Python agent, any framework, run by a generated script.";
const NO_EXPERIMENT =
  "It creates its own run and uploads each row's result. This experiment has no id yet, so the run is not listed in it: to list it in an experiment, set EXPERIMENT_ID at the top of run_and_upload.py to that experiment's id.";
const ADMIN_URL = `${DOCS_URL}#for-administrators`;
const OLD_LINES = [
  /Ask your administrator/,
  /isn't available on this deployment yet/,
  /Not available on this deployment yet/,
];
const HEX = "fedcba9876543210".repeat(4);
const WHEEL = `https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl#sha256=${HEX}`;
const CTX = {
  dataset: { id: "0b6f3f1e-1111-4222-8333-444455556666", name: "Tickets" },
  evals: ["Tone"],
  experimentId: "7d1c2b3a-aaaa-4bbb-8ccc-ddddeeeeffff",
  runName: "Support bot",
};

const REPO_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../../../../..",
);

let warn;
beforeEach(() => {
  gate.published = undefined;
  harness.url = {};
  harness.setUrl.mockReset();
  usePickerUi.setState({ deepEntry: null });
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  delete window.__FUTURE_AGI_CONFIG__;
  warn.mockRestore();
});

function mountPicker() {
  const onAddCard = vi.fn();
  const onAddR4 = vi.fn();
  render(
    <div role="dialog" aria-label="New experiment" tabIndex={-1}>
      <SourcePicker
        datasetKind="rows"
        runLabel="#1A"
        onAddCard={onAddCard}
        onAddR4={onAddR4}
        sdkContext={CTX}
      />
    </div>,
  );
  return { onAddCard, onAddR4 };
}

const cards = (onPick = () => {}) =>
  render(
    <SourceCards
      datasetKind="rows"
      recommended={null}
      wide
      query=""
      onQuery={() => {}}
      searchRef={{ current: null }}
      onPickCard={onPick}
      onPickEntry={() => {}}
      availability={undefined}
    />,
  );

const uploadTile = () => catalogEntry("upload");

describe("the exact copy is exported once", () => {
  it("sdkRunner exports the lines and the docs address verbatim", () => {
    expect(sdkRunner.SDK_NOT_PUBLISHED_LINE).toBe(NOT_PUBLISHED);
    expect(sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE).toBe(UPLOAD_NEEDS_CLI);
    expect(sdkRunner.YOUR_CODE_DOCS_URL).toBe(DOCS_URL);
  });
});

describe("OME-403: released default build (publish switch on)", () => {
  it("opens Your code and Upload results with SdkDoorPanel and the working script", () => {
    expect(sdkRunner.SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    expect(tileUnavailableReason(uploadTile())).toBeNull();
    const added = mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    const panel = screen.getByTestId("sdk-door-code");
    expect(screen.queryByTestId("your-code-runner")).toBeNull();
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      sdkRunner.SDK_INSTALL_LINE,
    );
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      `DATASET_ID = "${CTX.dataset.id}"`,
    );
    expect(screen.getByTestId("sdk-door-command").textContent).toMatch(
      /^python run_and_upload\.py --agent /,
    );
    expect(added.onAddCard).not.toHaveBeenCalled();
    expect(added.onAddR4).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("sdk-door-back"));
    expect(screen.queryByTestId("sdk-door-code")).toBeNull();
    expect(panel).not.toBeInTheDocument();
  });

  it("the card lists Python and TypeScript on the released build", () => {
    cards();
    expect(screen.getByTestId("source-card-code").textContent).toContain(
      "Your Python or TypeScript agent, any framework.",
    );
  });
});

describe("with the publish switch off (fallback gate)", () => {
  beforeEach(() => {
    gate.published = false;
  });

  it("shows the Your code card in step 1, pickable", () => {
    expect(sdkRunner.sdkCommandsAvailable()).toBe(false);
    const onPick = vi.fn();
    cards(onPick);
    const card = screen.getByTestId("source-card-code");
    expect(card.getAttribute("aria-disabled")).toBeNull();
    expect(card.textContent).toContain("Your code (SDK / CLI)");
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", expect.anything());
    expect(cardUnavailableReason(stepCard("code"))).toBeNull();
    expect(stepWayNames()).toContain("Your code (SDK / CLI)");
  });

  it("picking it opens the fallback script panel with every step", () => {
    const added = mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    const panel = screen.getByTestId("your-code-runner");
    expect(screen.queryByTestId("sdk-door-code")).toBeNull();
    expect(screen.getByTestId("your-code-runner-missing").textContent).toBe(
      NOT_PUBLISHED,
    );
    const install = screen.getByTestId("your-code-runner-install").textContent;
    expect(install).toMatch(/^pip install /);
    expect(install).toMatch(/\brequests\b/);
    const keys = screen.getByTestId("your-code-runner-keys").textContent;
    expect(keys).toContain("FI_API_KEY");
    expect(keys).toContain("FI_SECRET_KEY");
    expect(keys).toContain("FI_BASE_URL");
    const file = screen.getByTestId("your-code-runner-file");
    expect(file.textContent).toContain(`DATASET_ID = "${CTX.dataset.id}"`);
    expect(file.textContent).toContain(`EXPERIMENT_ID = "${CTX.experimentId}"`);
    expect(file.textContent).toContain("/model-hub/experiment-runs/");
    expect(
      within(panel).getByRole("button", { name: "Copy run_and_upload.py" }),
    ).toBeInTheDocument();
    expect(
      within(panel).getByRole("button", { name: "Download run_and_upload.py" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("your-code-runner-command").textContent).toMatch(
      /^python run_and_upload\.py/,
    );
    // Opening the panel adds no run and moves to no other level.
    expect(added.onAddCard).not.toHaveBeenCalled();
    expect(added.onAddR4).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("sdk-door-back"));
    expect(screen.queryByTestId("your-code-runner")).toBeNull();
    expect(screen.getByTestId("source-card-code")).toBeInTheDocument();
  });

  it("the card says Python only while the fallback panel is active", () => {
    cards();
    const card = screen.getByTestId("source-card-code");
    expect(card.textContent).toContain(RUNNER_LINE);
    expect(card.textContent).not.toMatch(/TypeScript/);
  });

  it("without an experiment id the panel says the run is not listed and how to list it", () => {
    render(
      <div role="dialog" aria-label="New experiment" tabIndex={-1}>
        <SourcePicker
          datasetKind="rows"
          onAddCard={vi.fn()}
          onAddR4={vi.fn()}
          sdkContext={{ ...CTX, experimentId: null }}
        />
      </div>,
    );
    fireEvent.click(screen.getByTestId("source-card-code"));
    expect(screen.getByTestId("your-code-runner-file").textContent).toContain(
      'EXPERIMENT_ID = ""',
    );
    expect(
      screen.getByTestId("your-code-runner-no-experiment").textContent,
    ).toBe(NO_EXPERIMENT);
  });

  it("a search Enter on Your code picks the card", () => {
    const onPickCard = vi.fn();
    render(
      <SourceCards
        datasetKind="rows"
        query="your code"
        onQuery={() => {}}
        searchRef={{ current: null }}
        onPickCard={onPickCard}
        onPickEntry={() => {}}
        availability={undefined}
      />,
    );
    fireEvent.keyDown(screen.getByTestId("source-search"), { key: "Enter" });
    expect(onPickCard).toHaveBeenCalledWith("code", expect.anything());
  });

  it("the panel links to the Your code docs and Upload results is offered directly", () => {
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    const panel = screen.getByTestId("your-code-runner");
    expect(
      within(panel).getByRole("link", { name: DOCS_TEXT }).getAttribute("href"),
    ).toBe(DOCS_URL);
    expect(
      within(panel)
        .getAllByRole("link")
        .map((a) => a.getAttribute("href")),
    ).toContain(ADMIN_URL);
    cleanup();
    render(<CatalogTile entry={uploadTile()} onPick={() => {}} />);
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile.getAttribute("aria-disabled")).toBeNull();
  });

  it("no blocked state asks for an administrator or says not on this deployment", () => {
    expect(tileUnavailableReason(uploadTile())).toBeNull();
    render(<CatalogTile entry={uploadTile()} onPick={() => {}} />);
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile.getAttribute("aria-disabled")).toBeNull();
    cleanup();
    cards();
    expect(screen.queryByTestId("code-unavailable-line")).toBeNull();
    const step1 = screen.getByTestId("source-cards").textContent;
    cleanup();
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    const panel = screen.getByTestId("your-code-runner").textContent;
    const waiting = launchedHowLine([{ mode: "local" }]);
    expect(waiting).toContain(UPLOAD_NEEDS_CLI);
    [step1, panel, waiting, tile.textContent].forEach((text) =>
      OLD_LINES.forEach((re) => expect(text).not.toMatch(re)),
    );
  });

  it("the docs link resolves to a page in this repo with the administrators heading", () => {
    const rel = DOCS_URL.split("/blob/main/")[1];
    const file = path.join(REPO_ROOT, rel);
    expect(fs.existsSync(file), rel).toBe(true);
    const text = fs.readFileSync(file, "utf8");
    expect(text).toMatch(/^## For administrators\s*$/m);
  });
});

describe("with the publish switch off and a valid release-candidate wheel set", () => {
  beforeEach(() => {
    gate.published = false;
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: WHEEL };
  });
  it("the Your code card opens SdkDoorPanel with the hash-pinned wheel", () => {
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    expect(screen.getByTestId("sdk-door-code")).toBeInTheDocument();
    expect(screen.queryByTestId("your-code-runner")).toBeNull();
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      `pip install -U "futureagi @ ${WHEEL}" fi-instrumentation-otel requests`,
    );
    cleanup();
    cards();
    expect(screen.getByTestId("source-card-code").textContent).toContain(
      "Your Python or TypeScript agent, any framework.",
    );
  });
});
