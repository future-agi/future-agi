import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import meMaintainer from "../__fixtures__/me-maintainer.json";
import HubAuditPage from "../HubAuditPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// The audit log answers "what happened to this entry?": it is asked by name,
// and each row says and links what it is about.

const AUDIT = "/omega-hub/v1/review/audit";
const ID = "695a3f52-6c7e-45e1-b564-e6d8a7687a52";
const row = (targetType, about, more = {}) => ({
  id: `${targetType}-${about}`,
  at: "2026-12-25T10:00:00Z",
  actor: "b@example.com",
  actorKind: "user",
  action: `${targetType}.changed`,
  targetType,
  targetId: ID,
  about,
  data: {},
  ...more,
});

function open(results, at = "/dashboard/hub/review/audit") {
  respond([
    ["get", AUDIT, { count: results.length, results }],
    ["get", "/omega-hub/v1/me", meMaintainer],
    ["get", /^\/omega-hub\/v1\/review\//, { count: 0, results: [] }],
  ]);
  renderAt(<HubAuditPage />, { at });
}
const asked = () =>
  calls.filter((call) => call.path === AUDIT).map((call) => call.params);

beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));

describe("the audit log", () => {
  it.each([
    ["submission", "tide/times@1.0.0", `/dashboard/hub/review/${ID}`],
    ["version", "tide/times@1.0.0", "/dashboard/hub/tide/times"],
    ["entry", "tide/times", "/dashboard/hub/tide/times"],
    ["publisher", "tide", "/dashboard/hub/publishers/tide"],
  ])("a row about a %s names and links it", async (type, about, href) => {
    open([row(type, about)]);
    expect(await screen.findByRole("link", { name: about })).toHaveAttribute(
      "href",
      href,
    );
  });

  it("a row without a name shows the id", async () => {
    open([row("token", null)]);
    const rows = await screen.findByTestId("hub-audit-rows");
    expect(rows).toHaveTextContent(`token ${ID}`);
    expect(within(rows).queryByRole("link")).toBeNull();
  });

  it("is asked for an entry by its name", async () => {
    open([]);
    fireEvent.change(await screen.findByLabelText("About"), {
      target: { value: "tide/times" },
    });
    await waitFor(() =>
      expect(asked()).toContainEqual(
        expect.objectContaining({ about: "tide/times" }),
      ),
    );
    expect(await screen.findByText("No events match")).toBeInTheDocument();
    expect(
      screen.getByText(/About takes an entry as publisher\/name/),
    ).toBeInTheDocument();
  });

  it("an address with the older targetId still finds its rows", async () => {
    open([], `/dashboard/hub/review/audit?targetId=${ID}`);
    expect(await screen.findByLabelText("About")).toHaveValue(ID);
    expect(asked()[0]).toMatchObject({ about: ID });
  });
});
