import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { renderSandboxes } from "./helpers";
import { SANDBOX_ID, pausable, pauseApi } from "./pauseFixture";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { display_mode: "oss", features: {} },
    isLoading: false,
    isError: false,
  }),
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const route = `/dashboard/sandboxes/${SANDBOX_ID}`;

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

async function open(view, overrides) {
  const api = pauseApi(view, overrides);
  const rendered = renderSandboxes(<SandboxDetailPage />, { api, route });
  await screen.findByTestId("sandbox-state");
  return { api, ...rendered };
}

describe("Hibernate", () => {
  it("says before and after that running programs end and the files stay", async () => {
    const { api } = await open(
      pausable({ actions: { pause: { available: false, reason: "off" } } }),
      { hibernate: vi.fn(async () => ({})) },
    );
    expect(
      await screen.findByTestId("sandbox-pause-unavailable"),
    ).toHaveTextContent(
      "Hibernate instead: it ends the programs running in this sandbox and keeps its files",
    );
    fireEvent.click(screen.getByTestId("sandbox-hibernate"));
    expect(
      await screen.findByText(
        /^Hibernated .+\. Programs that ran in it have ended; its files are kept\.$/,
      ),
    ).toBeInTheDocument();
    expect(api.hibernate).toHaveBeenCalledTimes(1);
  });
});
