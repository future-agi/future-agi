// The runtime log of an agent with several replicas: each has a log of its own,
// so the page says that and lets a person choose.
import React, { useState } from "react";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import LogsTab from "../detail/LogsTab";
import { detailView, fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

/** Each replica prints one line; without `replica` it is the first one's. */
const engine = (silent = []) =>
  fakeApi({
    logs: vi.fn((_id, { replica = 0, onEvent }) => ({
      close: vi.fn(),
      done: (async () => {
        await Promise.resolve();
        if (silent.includes(replica)) {
          onEvent({ event: "end", json: { reason: "nothing is running" } });
          return { ended: true };
        }
        const line = `error in replica ${replica}`;
        const at = new Date().toISOString();
        onEvent({ event: "log", json: { at, line, revision: 2, replica } });
        return new Promise(() => {});
      })(),
    })),
  });
const serving = (...indexes) =>
  detailView({
    replicas: indexes.map((index) => ({ index, state: "serving" })),
  });
const asked = (api) => api.logs.mock.calls.at(-1)[1].replica;
const choose = async (name) => {
  await userEvent.click(screen.getByRole("combobox", { name: "Replica" }));
  await userEvent.click(await screen.findByRole("option", { name }));
};

/** An agent that loses its third replica while its log is open. */
function ScaledDown() {
  const [deployment, setDeployment] = useState(() => serving(0, 1, 2));
  return (
    <>
      <button type="button" onClick={() => setDeployment(serving(0, 1))}>
        scale down
      </button>
      <LogsTab deployment={deployment} />
    </>
  );
}

describe("the runtime log of an agent with replicas", () => {
  it("is the first one's, says so, and shows another one when asked", async () => {
    const api = engine();
    renderDeployments(<LogsTab deployment={serving(0, 1)} />, { api });
    expect(await screen.findByText("error in replica 0")).toBeInTheDocument();
    expect(screen.getByTestId("logs-replica")).toHaveValue("0");
    expect(document.body).toHaveTextContent(
      "It has 2 replicas, each with its own log",
    );
    await choose("Replica 2");
    expect(await screen.findByText("error in replica 1")).toBeInTheDocument();
    expect(screen.queryByText("error in replica 0")).toBeNull();
    expect(asked(api)).toBe(1);
  });

  it("goes back to the first one when the chosen one is gone", async () => {
    const api = engine();
    renderDeployments(<ScaledDown />, { api });
    await choose("Replica 3");
    await waitFor(() => expect(asked(api)).toBe(2));
    await userEvent.click(screen.getByRole("button", { name: "scale down" }));
    await waitFor(() => expect(asked(api)).toBe(0));
  });

  it("says of one that does not run that another can have output", async () => {
    renderDeployments(<LogsTab deployment={serving(0, 1)} />, {
      api: engine([1]),
    });
    await choose("Replica 2");
    expect(
      await screen.findByText(
        "Replica 2 does not run now, so there is no output to read. Another replica can have some.",
      ),
    ).toBeInTheDocument();
  });

  it("offers no choice for an agent with one, nor in the build log", async () => {
    const api = engine();
    renderDeployments(<LogsTab deployment={serving(0)} />, { api });
    await screen.findByText("error in replica 0");
    expect(screen.queryByTestId("logs-replica")).toBeNull();
    // An older server takes no word it does not know.
    expect(asked(api)).toBeUndefined();
  });
});
