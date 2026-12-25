import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import official from "../__fixtures__/entry-official.json";
import meMaintainer from "../__fixtures__/me-maintainer.json";
import HubEntryPage from "../HubEntryPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8000" }));

const ENTRY = "/omega-hub/v1/entries/future-agi/first-agent";
const RESTORE = "/omega-hub/v1/review/entries/future-agi/first-agent/restore";
const gone = (category, at = "2026-10-14T09:00:00Z") =>
  Object.assign(new Error("gone"), {
    error: { code: "OMEGA_HUB_GONE", message: "Removed" },
    tombstone: {
      ref: "future-agi/first-agent",
      category,
      at,
    },
    statusCode: 410,
  });

// A removed entry; each restore moves it on to the next state.
function serve(...states) {
  let at = 0;
  const seen = ["2026-10-14T09:00:00Z", "2026-10-02T09:00:00Z"];
  respond([
    ["get", "/api/capabilities/", capabilitiesAnswer({ parts: [] })],
    ["get", "/omega-hub/v1/me", meMaintainer],
    [
      "post",
      RESTORE,
      () => {
        at += 1;
        return { ref: "future-agi/first-agent", status: states[at] };
      },
    ],
    [
      "get",
      ENTRY,
      () => {
        if (states[at] === "removed") throw gone("breaks Hub rules", seen[0]);
        if (states[at] === "unlisted") throw gone("publisher's request", seen[1]);
        return structuredClone(official);
      },
    ],
    ["get", `${ENTRY}/versions`, []],
    ["get", `${ENTRY}/remixes`, []],
    ["get", /^\/omega-hub\/v1\/publishers\//, official.publisher],
  ]);
}
const open = () =>
  renderAt(<HubEntryPage />, {
    path: "/dashboard/hub/:publisher/:name/:tab?",
    at: "/dashboard/hub/future-agi/first-agent",
  });
const restore = async () => {
  fireEvent.change(
    await screen.findByLabelText("Private note for the restore"),
    { target: { value: "The appeal was granted." } },
  );
  fireEvent.click(screen.getByTestId("hub-restore-button"));
};

describe("a maintainer restores an entry on its page", () => {
  it("shows the entry again after the restore", async () => {
    serve("removed", "listed");
    open();
    expect(await screen.findByTestId("hub-tombstone")).toHaveTextContent(
      "it breaks the Hub rules",
    );
    expect(await screen.findByTestId("hub-restore-button")).toBeInTheDocument();
    expect(screen.queryByTestId("hub-restore-for-publisher")).toBeNull();
    await restore();
    await waitFor(() =>
      expect(screen.queryByTestId("hub-tombstone")).toBeNull(),
    );
    expect(await screen.findByTestId("hub-more-button")).toBeInTheDocument();
  });

  it("says that an entry which its publisher had unlisted stays unlisted", async () => {
    serve("removed", "unlisted", "listed");
    open();
    await restore();
    expect(
      await screen.findByTestId("hub-restore-for-publisher"),
    ).toHaveTextContent(
      "This entry is off the Hub because its publisher wanted that, not because it breaks a rule. Restore it only when they want it public again.",
    );
    expect(screen.getByTestId("hub-tombstone")).toHaveTextContent(
      "Removed at the publisher's request.",
    );
    await restore();
    expect(await screen.findByTestId("hub-more-button")).toBeInTheDocument();
    expect(
      calls.filter(({ method, path }) => method === "post" && path === RESTORE),
    ).toHaveLength(2);
    // Each restore says which state of the page it was decided on.
    expect(
      calls
        .filter(({ method }) => method === "post")
        .map(({ data }) => data.removedAt),
    ).toEqual(["2026-10-14T09:00:00Z", "2026-10-02T09:00:00Z"]);
  });

  it("asks for the entry past the browser's store after a restore", async () => {
    serve("removed", "listed");
    open();
    await restore();
    expect(await screen.findByTestId("hub-more-button")).toBeInTheDocument();
    const after = calls.slice(calls.findIndex(({ path }) => path === RESTORE));
    const reads = after.filter(({ path }) => path === ENTRY);
    expect(reads[0].config).toMatchObject({
      adapter: "fetch",
      fetchOptions: { cache: "reload" },
    });
    // The page's own reading comes after it and takes the new answer.
    expect(reads.length).toBeGreaterThan(1);
  });

  it("reads the page again when somebody else was faster, and says so", async () => {
    let changed = false;
    const refused = "This entry has changed since you opened its page.";
    respond([
      [
        "post",
        RESTORE,
        () => {
          changed = true;
          throw Object.assign(new Error("refused"), {
            error: { code: "OMEGA_HUB_BAD_STATE", message: refused },
            statusCode: 409,
          });
        },
      ],
      [
        "get",
        ENTRY,
        () => {
          throw changed
            ? gone("publisher's request", "2026-10-02T09:00:00Z")
            : gone("breaks Hub rules");
        },
      ],
      ["get", "/api/capabilities/", capabilitiesAnswer({ parts: [] })],
      ["get", "/omega-hub/v1/me", meMaintainer],
    ]);
    open();
    await restore();
    expect(
      await screen.findByTestId("hub-restore-for-publisher"),
    ).toBeInTheDocument();
    expect(screen.getByText(refused)).toBeInTheDocument();
    // What was written is not lost.
    expect(screen.getByLabelText("Private note for the restore")).toHaveValue(
      "The appeal was granted.",
    );
  });
});
