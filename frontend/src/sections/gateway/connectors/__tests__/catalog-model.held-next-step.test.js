import { describe, expect, it } from "vitest";
import { deriveAppReadiness } from "../catalog-model";

import { heldNextStep, heldReason } from "../catalog-model";

const held = (id, name, group) => ({
  id,
  name,
  group,
  status: "coming_soon",
  default_provider: null,
  providers: [],
  servers: [],
});
const live = (id, name) => ({
  id,
  name,
  providers: [{ id: "futureagi-rest", credential: { kind: "api_key" } }],
  servers: [],
});

const gmail = held("gmail", "Gmail", "google");
const calendar = held("google-calendar", "Google Calendar", "google");
const teams = held("microsoft-teams", "Microsoft Teams", "microsoft");
const page = [
  gmail,
  calendar,
  teams,
  live("agentmail", "AgentMail"),
  live("resend", "Resend"),
  live("calendly", "Calendly"),
  live("slack", "Slack"),
];

describe("a held Google app's reason", () => {
  it("names the Google sign-in gate, never the general line", () => {
    expect(heldReason(gmail)).toBe(
      "Google sign-in is not open in this deployment yet.",
    );
    expect(heldReason(calendar)).toBe(
      "Google sign-in is not open in this deployment yet.",
    );
  });

  it("keeps the Microsoft gate line for a Microsoft app", () => {
    expect(heldReason(teams)).toBe(
      "Microsoft sign-in is not open in this deployment yet.",
    );
  });
});

describe("what to do now about a held app", () => {
  it("offers Gmail's working mail apps from this page and who opens Google", () => {
    const step = heldNextStep(gmail, page);
    expect(step.instead).toEqual([
      { id: "agentmail", name: "AgentMail" },
      { id: "resend", name: "Resend" },
    ]);
    expect(step.text).toBe(
      "To read and send email now, connect AgentMail or Resend instead, or ask whoever runs this deployment to open Google sign-in.",
    );
  });

  it("gives every held app its own sentence", () => {
    const texts = [gmail, calendar, teams].map(
      (app) => heldNextStep(app, page).text,
    );
    expect(new Set(texts).size).toBe(3);
    expect(texts[1]).toMatch(/calendar events/);
    expect(texts[1]).toMatch(/Calendly/);
    expect(texts[2]).toMatch(/Slack/);
    expect(texts[2]).toMatch(/Microsoft sign-in/);
  });

  it("never names an alternative the page does not list or also holds", () => {
    const heldResend = held("resend", "Resend", null);
    const step = heldNextStep(gmail, [gmail, heldResend]);
    expect(step.instead).toEqual([]);
    expect(step.text).toBe(
      "To read and send email with Gmail, ask whoever runs this deployment to open Google sign-in.",
    );
  });

  it("returns nothing for an app that can be connected", () => {
    expect(heldNextStep(live("linear", "Linear"), page)).toBeNull();
  });
});

describe("a member reading a held app", () => {
  it("is told who can connect the alternative", () => {
    expect(heldNextStep(gmail, page, { canManage: false }).text).toBe(
      "To read and send email now, an Owner or Admin can connect AgentMail or Resend instead.",
    );
  });
});

it("never makes a held app eligible through a stale installed server", () => {
  expect(
    deriveAppReadiness(
      {
        status: "coming_soon",
        servers: [
          {
            server_id: "held",
            catalog_ref: "held/key@1",
            enabled: true,
            connected: true,
          },
        ],
      },
      { catalogCurrent: true, switchState: "on" },
    ),
  ).toMatchObject({ available: false, confirmed: false });
});
