import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { renderSandboxes } from "./helpers";
import {
  BANNED_WORDS,
  ERRORS,
  HELPER_LINE,
  MESSAGES,
  SANDBOX_ID,
  notPausable,
  pausable,
  paused,
  pauseApi,
} from "./pauseFixture";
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

describe("Pause: when it is offered", () => {
  it("shows Pause next to Hibernate, with the helper line, when actions.pause is true", async () => {
    await open(pausable());
    const pause = await screen.findByTestId("sandbox-pause");
    expect(pause).toHaveTextContent("Pause");
    expect(screen.getByTestId("sandbox-hibernate")).toHaveTextContent(
      "Hibernate",
    );
    expect(pause.parentElement.contains(screen.getByText(HELPER_LINE))).toBe(
      true,
    );
  });

  it.each([
    ["actions.pause is false", () => notPausable()],
    ["actions is absent", () => pausable({ actions: undefined })],
    ["actions.pause is absent", () => pausable({ actions: {} })],
  ])("shows no Pause when %s", async (_name, make) => {
    const first = await open(pausable());
    expect(await screen.findByTestId("sandbox-pause")).toBeInTheDocument();
    first.unmount();
    await open(make());
    expect(screen.getByTestId("sandbox-hibernate")).toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-pause")).toBeNull();
    expect(screen.queryByText(HELPER_LINE)).toBeNull();
  });

  it("shows no Pause for a non-creator whose view says pause is off", async () => {
    const first = await open(pausable());
    expect(await screen.findByTestId("sandbox-pause")).toBeInTheDocument();
    first.unmount();
    await open(notPausable({ actions: { pause: false }, readOnly: false }));
    expect(screen.queryByTestId("sandbox-pause")).toBeNull();
  });
});

describe("Pause: the action", () => {
  it("POSTs the pause, disables the button in flight, then reads Paused", async () => {
    let release;
    const { api } = await open(pausable(), {
      pause: vi.fn(
        () =>
          new Promise((resolve) => {
            release = () => resolve(paused());
          }),
      ),
    });
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    await waitFor(() => expect(api.pause).toHaveBeenCalledWith(SANDBOX_ID));
    expect(screen.getByTestId("sandbox-pause")).toBeDisabled();
    api.get.mockImplementation(async () => paused());
    release();
    await waitFor(() =>
      expect(screen.getByTestId("sandbox-state")).toHaveTextContent("Paused"),
    );
  });

  it("offers Resume (the existing call) and no Pause for a paused sandbox", async () => {
    const { api } = await open(paused());
    expect(screen.getByTestId("sandbox-state")).toHaveTextContent("Paused");
    expect(screen.queryByTestId("sandbox-pause")).toBeNull();
    fireEvent.click(await screen.findByTestId("sandbox-resume"));
    await waitFor(() => expect(api.resume).toHaveBeenCalledWith(SANDBOX_ID));
  });
});

describe("Pause: failures", () => {
  const cases = [
    ["403 not_creator", ERRORS.notCreator, MESSAGES.notCreator],
    ["404", ERRORS.gone, MESSAGES.gone],
    ["409 pause_unsupported", ERRORS.unsupported, MESSAGES.unsupported],
    ["502 pause_rollback_failed", ERRORS.rollback, MESSAGES.rollback],
  ];
  it.each(cases)("says the exact words for %s", async (_name, error, text) => {
    await open(pausable(), {
      pause: vi.fn(async () => {
        throw error();
      }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("names the state in plain words for a 409 conflict", async () => {
    const { api } = await open(pausable(), {
      pause: vi.fn(async () => {
        throw Object.assign(ERRORS.conflict(), {
          detail: { state: "hibernated" },
        });
      }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    expect(
      await screen.findByText(MESSAGES.conflict("hibernated")),
    ).toBeInTheDocument();
    expect(api.pause).toHaveBeenCalledTimes(1);
  });

  it("says the limit sentence when Resume hits the running-sandbox limit", async () => {
    await open(paused(), {
      resume: vi.fn(async () => {
        throw ERRORS.quota();
      }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-resume"));
    expect(await screen.findByText(MESSAGES.quota)).toBeInTheDocument();
  });
});

describe("Pause: copy", () => {
  it("uses none of the banned words", () => {
    const words = [
      HELPER_LINE,
      ...Object.values(MESSAGES).filter((m) => typeof m === "string"),
      MESSAGES.conflict("frozen"),
    ];
    for (const text of words) expect(text).not.toMatch(BANNED_WORDS);
  });
});

describe("Pause: a 409 conflict's state", () => {
  const conflict = (detail) =>
    new OmegaError({
      state: "error",
      status: 409,
      code: "conflict",
      message: "x",
      detail,
    });

  it("reads detail.state from the error and does not re-read the sandbox", async () => {
    const { api } = await open(pausable(), {
      pause: vi.fn(async () => {
        throw conflict({ state: "hibernated" });
      }),
    });
    const reads = api.get.mock.calls.length;
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    expect(
      await screen.findByText(MESSAGES.conflict("hibernated")),
    ).toBeInTheDocument();
    expect(api.get.mock.calls.length).toBe(reads);
  });

  it("still names the state from a re-read when the error has no detail", async () => {
    const { api } = await open(pausable(), {
      pause: vi.fn(async () => {
        throw conflict(null);
      }),
    });
    api.get.mockImplementation(async () => pausable({ state: "frozen" }));
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    expect(
      await screen.findByText(MESSAGES.conflict("frozen")),
    ).toBeInTheDocument();
  });
});

describe("Pause: icons", () => {
  it("gives Hibernate a different icon from Pause", async () => {
    await open(pausable());
    const icon = (id) =>
      screen
        .getByTestId(id)
        .querySelector("[data-sandbox-icon]")
        .getAttribute("data-sandbox-icon");
    expect(icon("sandbox-pause")).toBe("pause");
    expect(icon("sandbox-hibernate")).not.toBe(icon("sandbox-pause"));
    expect(icon("sandbox-hibernate")).toBe("stop");
  });
});
