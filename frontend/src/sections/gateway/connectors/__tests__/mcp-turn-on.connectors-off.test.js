import { describe, expect, it } from "vitest";

import {
  connectorsOffText,
  mcpSwitch,
  turnOnAction,
  turnOnRefusal,
} from "../mcp-turn-on";

// The one line the page shows while connectors are off for the organization,
// worded for the person reading it.
describe("connectorsOffText", () => {
  it("tells an Owner or Admin who can connect that connecting an app turns connectors on", () => {
    expect(connectorsOffText({ canManage: true, canConnect: true })).toBe(
      "Connectors are off for this organization. Connecting an app turns them on.",
    );
  });

  it("tells a member whose connection turns connectors on", () => {
    expect(connectorsOffText({ canManage: false, canConnect: true })).toBe(
      "Connectors are off for this organization. They turn on when an Owner or Admin connects an app.",
    );
    expect(connectorsOffText({ canManage: false, canConnect: false })).toBe(
      "Connectors are off for this organization. They turn on when an Owner or Admin connects an app.",
    );
  });

  it("only says connectors are off to an admin on a deployment that cannot connect apps", () => {
    expect(connectorsOffText({ canManage: true, canConnect: false })).toBe(
      "Connectors are off for this organization.",
    );
  });

  it("speaks of connectors only, never of MCP or the MCP page", () => {
    for (const canManage of [true, false]) {
      for (const canConnect of [true, false]) {
        const text = connectorsOffText({ canManage, canConnect });
        expect(text).not.toMatch(/MCP|in the|An admin can/);
      }
    }
  });

  it("reads as a member's line when the role is not known", () => {
    expect(connectorsOffText()).toBe(
      "Connectors are off for this organization. They turn on when an Owner or Admin connects an app.",
    );
  });
});

it("distinguishes a pending or unread switch, explicit activated servers and a typed authority refusal", () => {
  const data = {
    mcp: {
      enabled: false,
      servers: {
        explicit: { enabled: true },
        unknown: {},
        off: { enabled: false },
      },
    },
  };
  expect(
    mcpSwitch({ data, isPending: true }, { knownActivationOnly: true }),
  ).toEqual({ state: "loading", saved: 0 });
  expect(
    mcpSwitch({ data, isError: true }, { knownActivationOnly: true }),
  ).toEqual({ state: "unread", saved: 0 });
  expect(mcpSwitch({ data }, { knownActivationOnly: true })).toEqual({
    state: "off",
    saved: 1,
  });
  expect(
    turnOnRefusal({ message: "connector_mcp_turn_on_not_allowed" }),
  ).toBeNull();
  expect(turnOnAction("connect", { state: "loading" })).toMatchObject({
    waiting: true,
  });
});
