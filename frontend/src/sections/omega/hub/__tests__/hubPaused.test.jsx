import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ProductGate from "src/sections/omega/shell/ProductGate";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import official from "../__fixtures__/entry-official.json";
import meMaintainer from "../__fixtures__/me-maintainer.json";
import meUser from "../__fixtures__/me-user.json";
import versions from "../__fixtures__/versions.json";
import HubBlocklistPage from "../HubBlocklistPage";
import HubEntryPage from "../HubEntryPage";
import HubPublishersPage from "../HubPublishersPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8000" }));

// A paused Hub still answers every read and every take-down (omega_rollout/hub_gate.py), and a bad
// entry is the usual reason for a pause. So its pages stay, each under a notice.

const ENTRY = "/omega-hub/v1/entries/future-agi/first-agent";
const REMOVE = "/omega-hub/v1/review/entries/future-agi/first-agent/remove";
const PAUSED = {
  error: { code: "product_paused", message: "Hub is paused. Try again later." },
};

function open(page, { me = meUser, paused = ["hub"], ...route }) {
  respond([
    ["get", "/api/capabilities/", capabilitiesAnswer({ paused })],
    ["get", "/omega-hub/v1/me", me],
    ["get", ENTRY, structuredClone(official)],
    ["get", `${ENTRY}/versions`, versions],
    ["get", `${ENTRY}/remixes`, []],
    ["get", "/omega-hub/v1/publishers", { count: 0, results: [] }],
    ["get", /^\/omega-hub\/v1\/review\//, { count: 0, results: [] }],
    ["post", REMOVE, {}],
    ["post", /./, PAUSED, 503],
  ]);
  renderAt(<ProductGate product="hub">{page}</ProductGate>, route);
}

const openEntry = (options) =>
  open(<HubEntryPage />, {
    path: "/dashboard/hub/:publisher/:name/:tab?",
    at: "/dashboard/hub/future-agi/first-agent",
    ...options,
  });

beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));
afterEach(() => vi.unstubAllEnvs());

describe("While the Hub is paused", () => {
  it("a list stays open and the notice says what waits and what still works", async () => {
    open(<HubPublishersPage />, { at: "/dashboard/hub/publishers" });
    expect(
      await screen.findByRole("heading", { level: 1, name: "Publishers" }),
    ).toBeInTheDocument();
    const notice = screen.getByTestId("hub-paused-notice");
    expect(notice).toHaveTextContent(
      "Uploads, checks, reviews and likes wait until the Hub is back",
    );
    expect(notice).toHaveTextContent("You can still withdraw a submission");
    expect(notice).not.toHaveTextContent("As a maintainer");
  });

  it("a maintainer reaches an entry and removes it", async () => {
    openEntry({ me: meMaintainer });
    const more = await screen.findByRole("button", { name: "More" });
    expect(screen.getByTestId("hub-paused-notice")).toHaveTextContent(
      "As a maintainer you can still remove, unrank or yank an entry",
    );
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), {
      target: { value: "Sends keys to a stranger." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(calls).toContainEqual(
        expect.objectContaining({ method: "post", path: REMOVE }),
      ),
    );
  });

  it("a maintainer reaches the blocklist", async () => {
    open(<HubBlocklistPage />, {
      me: meMaintainer,
      at: "/dashboard/hub/review/blocklist",
    });
    expect(
      await screen.findByRole("heading", { level: 1, name: "Blocklist" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("hub-paused-notice")).toBeInTheDocument();
  });

  it("what has to wait is refused in the server's own words", async () => {
    openEntry();
    fireEvent.click(await screen.findByTestId("hub-like-button"));
    expect(
      await screen.findByText("Hub is paused. Try again later."),
    ).toBeInTheDocument();
  });

  it("no notice stands there once the Hub is back", async () => {
    openEntry({ paused: [] });
    expect(await screen.findByTestId("hub-entry-header")).toBeInTheDocument();
    expect(screen.queryByTestId("hub-paused-notice")).toBeNull();
  });
});
