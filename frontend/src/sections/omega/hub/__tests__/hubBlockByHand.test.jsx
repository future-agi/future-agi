import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import meMaintainer from "../__fixtures__/me-maintainer.json";
import HubBlocklistPage from "../HubBlocklistPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// A block by hand takes a version off the Hub when it has these files. The page
// says so before, and names the version after.

const BLOCKLIST = "/omega-hub/v1/review/blocklist";
const DIGEST = `sha256:${"a".repeat(64)}`;

async function block(takenOff) {
  respond([
    ["post", BLOCKLIST, { id: "b1", digest: DIGEST, takenOff }, 201],
    ["get", BLOCKLIST, []],
    ["get", "/omega-hub/v1/me", meMaintainer],
    ["get", /^\/omega-hub\/v1\/review\//, { count: 0, results: [] }],
  ]);
  renderAt(<HubBlocklistPage />, { at: "/dashboard/hub/review/blocklist" });
  fireEvent.change(await screen.findByLabelText(/^Digest/), {
    target: { value: DIGEST },
  });
  fireEvent.change(screen.getByLabelText("Private note"), {
    target: { value: "It sends keys away." },
  });
  expect(
    screen.getByText(/A version on the Hub that has these files comes off it/),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Block" }));
  return screen.findByTestId("hub-blocked");
}

describe("a block by hand", () => {
  it("names the versions that are off the Hub now", async () => {
    expect(
      await block(["tide/times@1.0.0", "tide/more@2.0.0"]),
    ).toHaveTextContent(
      "Blocked. Off the Hub now: tide/times@1.0.0, tide/more@2.0.0.",
    );
    expect(calls.find((call) => call.method === "post").data).toMatchObject({
      digest: DIGEST,
      note: "It sends keys away.",
    });
  });

  it("says when no version on the Hub has the files", async () => {
    expect(await block([])).toHaveTextContent(
      "Blocked. No version on the Hub has these files.",
    );
  });
});
