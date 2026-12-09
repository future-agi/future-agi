// OME-403: the panel behind the Your code card and the Upload results tile
// (switch on): the published install line, credentials, run_and_upload script,
// and runnable command.
import React from "react";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SdkDoorPanel from "../SdkDoorPanel";
import SourceCards from "../SourceCards";
import CatalogTile from "../CatalogTile";
import { heldEntriesFor } from "../catalog";
import { SDK_INSTALL_LINE } from "src/sections/develop-detail/Experiment/sdkRunner";

vi.mock(
  "../../../develop-detail/Experiment/sdkRunner",
  async (importOriginal) => ({
    ...(await importOriginal()),
    SDK_RUN_COMMANDS_PUBLISHED: true,
    sdkCommandsAvailable: () => true,
  }),
);
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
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

const EXP = "5d1f0a52-3a1e-4f43-9d7b-0c6a1f3a8b11";
const CTX = {
  dataset: { id: "d-1", name: "Support tickets" },
  evals: ["Tone", "Groundedness"],
  experimentId: EXP,
  runName: "baseline",
};

afterEach(cleanup);

describe("SdkDoorPanel", () => {
  it("code: published install line, credentials, script and run command", () => {
    render(<SdkDoorPanel door="code" context={CTX} />);
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      SDK_INSTALL_LINE,
    );
    expect(screen.getByTestId("sdk-door-credentials").textContent).toMatch(
      /FI_API_KEY.*FI_SECRET_KEY/,
    );
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      `DATASET_ID = "${CTX.dataset.id}"`,
    );
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      `EXPERIMENT_ID = "${EXP}"`,
    );
    expect(screen.getByTestId("sdk-door-command").textContent).toBe(
      "python run_and_upload.py --agent agent.py:target",
    );
  });
  it("upload: the script command and the line format", () => {
    render(<SdkDoorPanel door="upload" context={CTX} />);
    expect(screen.getByTestId("sdk-door-command").textContent).toBe(
      "python run_and_upload.py --agent agent.py:target",
    );
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      "/model-hub/experiment-runs/",
    );
    const format = screen.getByTestId("sdk-door-line-format").textContent;
    for (const f of [
      "example_id",
      "trial",
      "output",
      "latency_ms",
      "cost_usd",
      "trace_id",
      "scores",
    ])
      expect(format).toContain(f);
  });
});

describe("the doors are enabled and send the pick", () => {
  it("the Your code card calls onPick with its id", () => {
    const onPick = vi.fn();
    render(
      <SourceCards
        datasetKind="text"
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
    const card = screen.getByTestId("source-card-code");
    expect(card.getAttribute("aria-disabled")).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", expect.anything());
    // Agent harness is offered in every build; Voice agent stays greyed.
    expect(
      screen.getByTestId("source-card-harness").getAttribute("aria-disabled"),
    ).toBeNull();
    expect(
      screen.getByTestId("source-card-voice").getAttribute("aria-disabled"),
    ).toBe("true");
  });
  it("the Upload results tile calls onPick", () => {
    const onPick = vi.fn();
    const upload = heldEntriesFor("running").find((e) => e.id === "upload");
    render(<CatalogTile entry={upload} onPick={onPick} />);
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile.getAttribute("aria-disabled")).toBeNull();
    fireEvent.click(tile);
    expect(onPick).toHaveBeenCalled();
  });
});
