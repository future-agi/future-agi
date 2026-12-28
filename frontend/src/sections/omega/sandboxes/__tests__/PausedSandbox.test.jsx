import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import DetailActions from "../detail/DetailActions";
import FilesTab from "../detail/FilesTab";
import RunTab from "../detail/RunTab";
import { STATE_FILTERS, filterSandboxes } from "../list/listView";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { PAUSED_AT } from "./pauseFixture";

// The server says "paused" as the state. An older one says "active" with the
// time of the pause.
describe.each([
  ["the state", { state: "paused", pausedAt: PAUSED_AT }],
  ["only the time of the pause", { state: "active", pausedAt: PAUSED_AT }],
])("a paused sandbox, when the server gives %s", (_name, fields) => {
  const sandbox = sandboxView({ ...fields, hibernatesAt: undefined });

  it("can be resumed, and offers nothing the server refuses", async () => {
    const api = fakeApi({
      resume: vi.fn(async () => sandboxView()),
      fork: vi.fn(),
      snapshot: vi.fn(),
    });
    renderSandboxes(<DetailActions sandbox={sandbox} />, { api });
    expect(screen.queryByTestId("sandbox-fork")).toBeNull();
    expect(screen.queryByTestId("sandbox-quick-snapshot")).toBeNull();
    fireEvent.click(screen.getByTestId("sandbox-resume"));
    await waitFor(() => expect(api.resume).toHaveBeenCalledTimes(1));
  });
});

it("a sandbox that needs recovery offers Resume and no Fork, which the server refuses", async () => {
  const sandbox = sandboxView({ state: "recovery_required" });
  const api = fakeApi({ resume: vi.fn(async () => sandboxView()) });
  renderSandboxes(<DetailActions sandbox={sandbox} />, { api });
  expect(screen.queryByTestId("sandbox-fork")).toBeNull();
  fireEvent.click(screen.getByTestId("sandbox-resume"));
  await waitFor(() => expect(api.resume).toHaveBeenCalledTimes(1));
});

describe("the pages of a paused sandbox", () => {
  const sandbox = sandboxView({ state: "paused", pausedAt: PAUSED_AT });

  it("the list has a filter for it", () => {
    expect(STATE_FILTERS).toContain("paused");
    const shown = filterSandboxes([sandboxView(), sandbox], {
      states: ["paused"],
    });
    expect(shown).toEqual([sandbox]);
  });

  it("Run says it is paused and that Resume starts it", () => {
    renderSandboxes(<RunTab sandbox={sandbox} caps={CAPS_V2} />);
    expect(screen.getByText("This sandbox is paused")).toBeInTheDocument();
    expect(screen.getByText(/when you resume it/)).toBeInTheDocument();
  });

  it("Files says they are kept", () => {
    renderSandboxes(<FilesTab sandbox={sandbox} caps={CAPS_V2} />);
    expect(
      screen.getByText("Files are kept while the sandbox is paused"),
    ).toBeInTheDocument();
  });
});
