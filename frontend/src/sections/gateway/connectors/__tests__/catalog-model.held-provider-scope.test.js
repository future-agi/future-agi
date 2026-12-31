import { describe, expect, it } from "vitest";

import {
  APP_STATUS,
  appStatus,
  connectableApps,
  currentProvider,
  groupCatalogVariants,
  heldNextStep,
  heldReason,
  isOAuthApp,
} from "../catalog-model";

// The cards the live catalog sends for Gmail: FutureAGI's own REST sign-in,
// served, beside Google's preview MCP server, which this release holds. The
// hold's one code names Microsoft for a Google app too.
const signIn = { mode: "per_user", kind: "oauth" };
const rest = {
  id: "futureagi-rest",
  kind: "rest",
  credential: signIn,
  connect: {
    served: true,
    state: "ready",
    one_click_ready: true,
    reason: "",
    own_app: { client_group: "google", redirect_uri: "", required: false },
  },
};
const heldProvider = (id = "google-mcp") => ({
  id,
  kind: "vendor_mcp",
  credential: signIn,
  connect: {
    served: false,
    state: "unavailable",
    one_click_ready: false,
    reason: "microsoft_coming_soon",
  },
});
const app = (id, name, group, providers, rest_ = {}) => ({
  id,
  name,
  group,
  auth_kind: "oauth_client_needed",
  default_provider: providers[0]?.id ?? null,
  providers,
  servers: [],
  ...rest_,
});
const capabilities = {
  ownAppStorable: true,
  upstreamOAuth: true,
  k2Apps: true,
};
const only = (value, options = capabilities) =>
  connectableApps([value], options)[0];

describe("an app with a served provider and a held one", () => {
  it.each([
    ["gmail", "Gmail"],
    ["google-calendar", "Google Calendar"],
  ])("offers %s through the served provider alone", (id, name) => {
    const shown = only(app(id, name, "google", [rest, heldProvider()]));
    expect(appStatus(shown)).toBe(APP_STATUS.AVAILABLE);
    expect(shown.default_provider).toBe("futureagi-rest");
    expect(shown.providers).toEqual([rest]);
    expect(currentProvider(shown)).toEqual(rest);
    expect(isOAuthApp(shown)).toBe(true);
    expect(heldNextStep(shown, [shown])).toBeNull();
    const [grouped] = groupCatalogVariants([shown]);
    expect(appStatus(grouped)).toBe(APP_STATUS.AVAILABLE);
  });

  it("does not depend on which provider comes first or is the default", () => {
    const shown = only(app("gmail", "Gmail", "google", [heldProvider(), rest]));
    expect(appStatus(shown)).toBe(APP_STATUS.AVAILABLE);
    expect(shown.default_provider).toBe("futureagi-rest");
  });

  it("stays held when the API holds the app", () => {
    const shown = only(
      app("gmail", "Gmail", "google", [rest, heldProvider()], {
        status: "coming_soon",
      }),
    );
    expect(appStatus(shown)).toBe(APP_STATUS.COMING_SOON);
    expect(shown.providers).toEqual([heldProvider()]);
  });

  it("stays held when this page cannot connect the other provider", () => {
    const needsOwnApp = {
      ...rest,
      connect: {
        ...rest.connect,
        state: "registration_required",
        one_click_ready: false,
        own_app: { ...rest.connect.own_app, required: true },
      },
    };
    const gmail = app("gmail", "Gmail", "google", [
      needsOwnApp,
      heldProvider(),
    ]);
    expect(appStatus(only(gmail))).toBe(APP_STATUS.AVAILABLE);
    expect(
      appStatus(only(gmail, { ...capabilities, ownAppStorable: false })),
    ).toBe(APP_STATUS.COMING_SOON);
  });
});

describe("an app whose every provider is held", () => {
  it.each([
    ["google-tasks", "Google Tasks", "google", ["futureagi-rest"]],
    ["microsoft-excel", "Microsoft Excel", "microsoft", ["futureagi-rest"]],
    [
      "microsoft-outlook",
      "Microsoft Outlook",
      "microsoft",
      ["futureagi-rest", "workiq"],
    ],
  ])("keeps %s held with nothing to connect", (id, name, group, providers) => {
    const shown = only(app(id, name, group, providers.map(heldProvider)));
    expect(appStatus(shown)).toBe(APP_STATUS.COMING_SOON);
    expect(shown.default_provider).toBeNull();
    expect(currentProvider(shown)).toBeNull();
    expect(isOAuthApp(shown)).toBe(false);
  });
});

describe("whose sign-in a held app waits for", () => {
  const held = (id, name, group) =>
    app(id, name, group, [heldProvider("futureagi-rest")], {
      status: "coming_soon",
      default_provider: null,
    });
  const GOOGLE = "Google sign-in is not open in this deployment yet.";
  const MICROSOFT = "Microsoft sign-in is not open in this deployment yet.";

  it.each([
    ["gmail", "google"],
    ["google-calendar", "google"],
    ["google-tasks", "google"],
    ["google-analytics", "google"],
    ["google-meet", "google"],
    // Google apps the catalog files in no group of its own.
    ["google-chat", "other"],
    ["gmail", undefined],
  ])("reads Google for %s (group %s), never Microsoft", (id, group) => {
    const card = held(id, "The app", group);
    expect(heldReason(card)).toBe(GOOGLE);
    const { text } = heldNextStep(card);
    expect(text).toContain("open Google sign-in");
    expect(text).not.toContain("Microsoft");
  });

  it.each([
    ["microsoft-excel", "microsoft"],
    ["microsoft-365", "other"],
    ["microsoft-teams", undefined],
  ])("reads Microsoft for %s (group %s)", (id, group) => {
    const card = held(id, "The app", group);
    expect(heldReason(card)).toBe(MICROSOFT);
    expect(heldNextStep(card).text).toContain("open Microsoft sign-in");
  });

  // Both reported the shared code on the live catalog, 31 December 2026.
  it.each([
    ["spotify", "Spotify"],
    ["azure-devops", "Azure DevOps"],
  ])("names %s itself, in neither group", (id, name) => {
    expect(heldReason(held(id, name, "other"))).toBe(
      `${name} sign-in is not open in this deployment yet.`,
    );
  });

  it("reads the hold from a saved server's start too", () => {
    const card = {
      ...held("gmail", "Gmail", "google"),
      providers: [],
      servers: [
        { server_id: "gmail", start: { reason: "microsoft_coming_soon" } },
      ],
    };
    expect(heldReason(card)).toBe(GOOGLE);
  });
});
