import { describe, expect, it } from "vitest";

import {
  APP_STATUS,
  appAuthBadge,
  filterApps,
  heldBadgeLabel,
  isByoOAuthApp,
  isOAuthApp,
} from "../catalog-model";

describe("Connector OAuth honesty and API key only labels", () => {
  it("labels Jira, Confluence, and Shopify as API key only when marked api_key_only", () => {
    for (const [id, name] of [
      ["jira", "Jira"],
      ["confluence", "Confluence"],
      ["shopify", "Shopify"],
    ]) {
      const app = {
        id,
        name,
        auth_mode: "api_key",
        api_key_only: true,
        auth_label: "API key only",
        providers: [
          {
            id: "futureagi-rest",
            credential: { mode: "shared", kind: "api_key", label: `${name} API key` },
          },
        ],
      };

      expect(appAuthBadge(app)?.label).toBe("API key only");
      expect(isOAuthApp(app)).toBe(false);
      expect(isByoOAuthApp(app)).toBe(false);
    }
  });

  it("keeps oauth_not_built REST OAuth2 apps without API key neutral and excludes them from OAuth filters", () => {
    const quickbooks = {
      id: "quickbooks",
      name: "QuickBooks",
      status: APP_STATUS.COMING_SOON,
      auth_mode: "oauth",
      oauth_readiness: "oauth_not_built",
      unavailable_reason: "oauth_not_built",
      api_key_only: false,
      auth_label: "Not available yet",
      providers: [
        {
          id: "futureagi-rest",
          oauth_readiness: "oauth_not_built",
          credential: { mode: "per_user", kind: "oauth2", label: "QuickBooks OAuth" },
          connect: { served: false, reason: "connector_oauth_not_built" },
        },
      ],
    };

    expect(heldBadgeLabel(quickbooks)).toBe("Not available yet");
    expect(isOAuthApp(quickbooks)).toBe(false);
    expect(isByoOAuthApp(quickbooks)).toBe(false);
    expect(filterApps([quickbooks], { view: "all", auth: "oauth" })).toEqual([]);
    expect(filterApps([quickbooks], { view: "all", auth: "byo_oauth" })).toEqual([]);
  });
});
