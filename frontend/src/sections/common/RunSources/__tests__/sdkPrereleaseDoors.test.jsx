// OME-403: the script doors are open by default (SDK_RUN_COMMANDS_PUBLISHED = true);
// when the publish switch is off, a hash-pinned release-candidate wheel
// (VITE_SDK_PRERELEASE_INSTALL) still opens them and invalid values hold them.
import React from "react";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({ published: undefined }));
vi.mock(
  "../../../develop-detail/Experiment/sdkRunner",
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

import SdkDoorPanel from "../SdkDoorPanel";
import SourceCards from "../SourceCards";
import CatalogTile from "../CatalogTile";
import { catalogEntry } from "../catalog";
import {
  SDK_INSTALL_LINE,
  SDK_RUN_COMMANDS_PUBLISHED,
  SDK_UPLOAD_NEEDS_CLI_LINE,
} from "src/sections/develop-detail/Experiment/sdkRunner";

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

const HEX = "fedcba9876543210".repeat(4);
const WHEEL = `https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl#sha256=${HEX}`;
const UPLOAD_LINE =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
const CTX = { dataset: { id: "d-1", name: "Tickets" }, evals: ["Tone"] };

const cards = (onPick = () => {}) =>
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

let warn;
beforeEach(() => {
  gate.published = undefined;
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  delete window.__FUTURE_AGI_CONFIG__;
  // Not restoreAllMocks: it would also reset the global matchMedia stub.
  warn.mockRestore();
});

describe("OME-403: released default state (publish switch on)", () => {
  it("opens Your code and Upload results with the published install line and no RC label", () => {
    expect(SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(SDK_UPLOAD_NEEDS_CLI_LINE).toBe(UPLOAD_LINE);
    const onPick = vi.fn();
    cards(onPick);
    const card = screen.getByTestId("source-card-code");
    expect(card.getAttribute("aria-disabled")).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", expect.anything());
    render(<CatalogTile entry={catalogEntry("upload")} onPick={() => {}} />);
    expect(
      screen.getByTestId("catalog-tile-upload").getAttribute("aria-disabled"),
    ).toBeNull();
  });

  it("shows the published install lines and the short snippet in SdkDoorPanel without RC lines", () => {
    render(<SdkDoorPanel door="code" context={CTX} />);
    // it opens on the CLI; the SDK is one click away
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      "npm i -g @future-agi/cli",
    );
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      "pip install -U futureagi",
    );
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      "from fi.platform import Client",
    );
    // the full script and its own install line wait in the closed section
    expect(screen.queryByTestId("sdk-door-standalone-script")).toBeNull();
    fireEvent.click(screen.getByTestId("sdk-door-standalone-toggle"));
    expect(screen.getByTestId("sdk-door-standalone-install").textContent).toBe(
      SDK_INSTALL_LINE,
    );
    expect(
      screen.getByTestId("sdk-door-standalone-script").textContent,
    ).toContain("/model-hub/experiment-runs/");
    expect(screen.queryByTestId("sdk-door-rc-label")).toBeNull();
    expect(screen.queryByTestId("sdk-door-sha256")).toBeNull();
    expect(screen.queryByTestId("sdk-door-https")).toBeNull();
  });
});

describe("with the publish switch off and a release-candidate wheel set", () => {
  beforeEach(() => {
    gate.published = false;
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: WHEEL };
  });
  it.each(["code", "upload"])(
    "%s panel shows the pinned install, hash, label and https line",
    (door) => {
      render(<SdkDoorPanel door={door} context={CTX} />);
      const panel = screen.getByTestId(`sdk-door-${door}`);
      const install = screen.getByTestId("sdk-door-install").textContent;
      const sha = screen.getByTestId("sdk-door-sha256").textContent;
      const label = screen.getByTestId("sdk-door-rc-label").textContent;
      const https = screen.getByTestId("sdk-door-https").textContent;
      const creds = screen.getByTestId("sdk-door-credentials").textContent;
      // a pinned wheel is a Python SDK build, so the panel opens on the SDK
      expect(install).toBe(`pip install -U "futureagi @ ${WHEEL}"`);
      fireEvent.click(screen.getByTestId("sdk-door-standalone-toggle"));
      expect(
        screen.getByTestId("sdk-door-standalone-install").textContent,
      ).toBe(
        `pip install -U "futureagi @ ${WHEEL}" fi-instrumentation-otel requests`,
      );
      expect(sha).toBe(`SHA-256: ${HEX}`);
      expect(label).toBe("Release candidate (0.8.0), staging test build");
      expect(https).toBe(
        "Use the https URL shown; plain http is not supported in this build.",
      );
      expect(creds).toMatch(/FI_API_KEY/);
      for (const line of [install, sha, label, https, creds])
        expect(line).not.toContain("http://");
      expect(panel.textContent).not.toContain("FI_ALLOW_INSECURE_HTTP");
    },
  );
  it("the Your code card and Upload results tile open", () => {
    const onPick = vi.fn();
    cards(onPick);
    const card = screen.getByTestId("source-card-code");
    expect(card.getAttribute("aria-disabled")).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", expect.anything());
    render(<CatalogTile entry={catalogEntry("upload")} onPick={() => {}} />);
    expect(
      screen.getByTestId("catalog-tile-upload").getAttribute("aria-disabled"),
    ).toBeNull();
  });
});

describe("with the publish switch off and nothing set", () => {
  beforeEach(() => {
    gate.published = false;
  });
  it("the Your code card stays in the grid and can be picked (its fallback script panel)", () => {
    const onPick = vi.fn();
    cards(onPick);
    const card = screen.getByTestId("source-card-code");
    expect(screen.getByTestId("source-card-grid")).toContainElement(card);
    expect(card.getAttribute("aria-disabled")).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", expect.anything());
    expect(screen.queryByTestId("code-unavailable-line")).toBeNull();
  });
  it("the Upload results tile is offered directly as an in-product run source", () => {
    render(<CatalogTile entry={catalogEntry("upload")} onPick={() => {}} />);
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile.getAttribute("aria-disabled")).toBeNull();
    expect(tile.textContent).not.toContain(UPLOAD_LINE);
  });
  it("the panel shows the plain install line and no label", () => {
    render(<SdkDoorPanel door="code" context={CTX} />);
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      "pip install -U futureagi",
    );
    expect(screen.queryByTestId("sdk-door-rc-label")).toBeNull();
    expect(screen.queryByTestId("sdk-door-sha256")).toBeNull();
    expect(screen.queryByTestId("sdk-door-https")).toBeNull();
  });
  it.each([
    `http://staging.example/a.whl#sha256=${HEX}`,
    `https://staging.example/a.whl#sha256=${HEX.toUpperCase()}`,
  ])("an invalid source (%s) leaves the held gate closed", (bad) => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: bad };
    const onPick = vi.fn();
    cards(onPick);
    // Your code still opens (its fallback script panel); Upload results stays offered.
    const card = screen.getByTestId("source-card-code");
    expect(card.getAttribute("aria-disabled")).toBeNull();
    expect(card).toHaveTextContent(
      "Your Python or TypeScript agent, run with the CLI or the SDK.",
    );
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("code", card);
    render(<CatalogTile entry={catalogEntry("upload")} onPick={() => {}} />);
    expect(
      screen.getByTestId("catalog-tile-upload").getAttribute("aria-disabled"),
    ).toBeNull();
  });
});
