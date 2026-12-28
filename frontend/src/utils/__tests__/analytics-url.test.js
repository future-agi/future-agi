import { describe, expect, it } from "vitest";
import {
  analyticsUrl,
  isOneTimeParam,
  ONE_TIME_PARAMS,
  ONE_TIME_SECRET_PARAMS,
  pageParamEntries,
  pageViewPath,
} from "../analytics-url";

const USER = "synthetic-user-3a90";
const CODE = "SYNTHETIC-LINK-CODE-c57e";

describe("analyticsUrl", () => {
  it.each([
    [
      `https://app.example.test/auth/jwt/verify/${USER}/${CODE}`,
      "https://app.example.test/auth/jwt/verify/:uuid/:token",
    ],
    [
      `https://app.example.test/auth/jwt/invitation/accept/${USER}/${CODE}?ref=mail`,
      "https://app.example.test/auth/jwt/invitation/accept/:uuid/:token?ref=mail",
    ],
    [
      `/auth/jwt/invitation/set-password/${USER}/${CODE}`,
      "/auth/jwt/invitation/set-password/:uuid/:token",
    ],
    [`/shared/${CODE}`, "/shared/:token"],
    [`/review/${CODE}?item=i1`, "/review/:token?item=i1"],
    [
      "/dashboard/develop/dataset-id/review/queue-id",
      "/dashboard/develop/dataset-id/review/queue-id",
    ],
  ])("reports the link %s by its route pattern", (href, expected) => {
    expect(analyticsUrl(href)).toBe(expected);
  });

  it.each([
    "sso_token",
    "access_token",
    "refresh_token",
    "is_new_user",
    "saml_code",
    "oauth_code",
    "onboarding_token",
    "onboarding_gcp_token",
    "aws_link_code",
    // The OpenID token, and any other marketplace sign-up name (onboarding_*).
    "id_token",
    "onboarding_partner_token",
    "Onboarding_Azure_Code",
    "code_challenge",
    "SAMLResponse",
    "SAMLRequest",
    "RelayState",
  ])("removes the %s query parameter and keeps the others", (name) => {
    expect(
      analyticsUrl(
        `https://app.example.test/dashboard/develop?tab=all&${name}=${CODE}&page=2`,
      ),
    ).toBe("https://app.example.test/dashboard/develop?tab=all&page=2");
    expect(analyticsUrl(`/dashboard?${name}=${CODE}`)).toBe("/dashboard");
  });

  it.each(["id_token", "onboarding_partner_token"])(
    "removes %s from a fragment, in capitals and when percent-encoded",
    (name) => {
      const encodedName = name.replace("_", "%5F");
      expect(
        analyticsUrl(`https://app.example.test/auth/jwt/login#${name}=${CODE}`),
      ).toBe("https://app.example.test/auth/jwt/login");
      expect(
        analyticsUrl(
          `https://app.example.test/dashboard#tab?${name.toUpperCase()}=${CODE}&view=grid`,
        ),
      ).toBe("https://app.example.test/dashboard#tab?view=grid");
      expect(analyticsUrl(`/dashboard#${encodedName}=${CODE}`)).toBe(
        "/dashboard",
      );
      expect(analyticsUrl(`/dashboard?${encodedName}=${CODE}&page=2`)).toBe(
        "/dashboard?page=2",
      );

      const inner = encodeURIComponent(`/dashboard?${name}=${CODE}`);
      const result = analyticsUrl(`/auth/jwt/login?returnTo=${inner}`);
      expect(result).not.toContain(CODE);
      expect(new URLSearchParams(result.split("?")[1]).get("returnTo")).toBe(
        "/dashboard",
      );
    },
  );

  it.each([
    "/saml2_auth/github/callback/",
    "/saml2_auth/microsoft/callback/",
    "/saml2_auth/auth/callback/",
    "/integrations/slack/callback/",
    "/falcon-ai/mcp-connectors/2b0c5e1e-0000-4000-8000-000000000001/oauth/callback/",
    "/mcp/authorize",
  ])("removes code and state on the sign-in step %s", (path) => {
    expect(
      analyticsUrl(
        `https://app.example.test${path}?code=${CODE}&state=${CODE}&lang=en`,
      ),
    ).toBe(`https://app.example.test${path}?lang=en`);
  });

  it("removes the c parameter on the SAML completion step only", () => {
    expect(
      analyticsUrl(`https://api.example.test/saml2_auth/complete/?c=${CODE}`),
    ).toBe("https://api.example.test/saml2_auth/complete/");
    expect(analyticsUrl("/dashboard/charts?c=3")).toBe("/dashboard/charts?c=3");
  });

  it("removes request_id, code and state from the authorization page address", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/mcp/authorize?request_id=${CODE}&client_id=synthetic-client&state=${CODE}`,
      ),
    ).toBe("https://app.example.test/mcp/authorize?client_id=synthetic-client");
    expect(analyticsUrl(`/mcp/authorize/?request_id=${CODE}`)).toBe(
      "/mcp/authorize/",
    );
  });

  it.each([
    "/mcp/oauth/authorize/",
    "/mcp/oauth/approve-info/",
    "/mcp/oauth/approve/",
    "/mcp/oauth/consent/",
    "/mcp/oauth/token/",
    "/mcp/authorize",
  ])(
    "removes request_id, code and state from %s, also under a path prefix",
    (route) => {
      for (const base of [
        "https://api.example.test",
        "https://api.example.test/api",
        "/backend/v1",
      ]) {
        expect(
          analyticsUrl(
            `${base}${route}?request_id=${CODE}&code=${CODE}&state=${CODE}&lang=en`,
          ),
        ).toBe(`${base}${route}?lang=en`);
      }
    },
  );

  it.each([
    "/mcp/authorize-help?request_id=req-1&code=python&state=open",
    "/dashboard/mcp/oauth/settings?request_id=req-1&state=open",
    "/mcp/oauth/tokens?code=python&state=open",
  ])("keeps request_id, code and state on the other page %s", (href) => {
    expect(analyticsUrl(href)).toBe(href);
  });

  it.each([
    "https://api.example.test/saml2_auth/complete/",
    "https://api.example.test/saml2_auth/github/callback/",
    "https://api.example.test/api/saml2_auth/microsoft/callback/",
    "/saml2_auth/auth/callback/",
  ])("removes token on the sign-in callback %s", (path) => {
    expect(analyticsUrl(`${path}?token=${CODE}&lang=en`)).toBe(
      `${path}?lang=en`,
    );
    expect(analyticsUrl(`${path}#token=${CODE}`)).toBe(path);
  });

  it.each([
    "/dashboard/settings/integrations",
    "https://app.example.test/dashboard/settings/integrations/",
    "https://app.example.test/dashboard/settings/workspace/ws-1/integrations",
    "/dashboard/settings/workspace/ws-1/integrations/",
  ])(
    "removes code and state from the GitHub install return on %s and keeps the rest",
    (path) => {
      expect(
        analyticsUrl(
          `${path}?github=complete&state=${CODE}&setup_action=install&code=${CODE}&installation_id=42`,
        ),
      ).toBe(`${path}?github=complete&setup_action=install&installation_id=42`);
      expect(analyticsUrl(`${path}?github=complete&state=${CODE}`)).toBe(
        `${path}?github=complete`,
      );
    },
  );

  it.each([
    "https://app.example.test/dashboard/gateway/logs?request_id=req-synthetic-01&page=2",
    "/dashboard/gateway/logs?request_id=req-synthetic-01",
    "https://app.example.test/dashboard/develop?code=python&state=open",
    "https://app.example.test/dashboard/settings?access=read&refresh=daily",
    "https://app.example.test/dashboard/usage?token=input&page=2",
    "https://app.example.test/dashboard/settings/integrations/conn-1?code=python&state=open",
    "https://app.example.test/dashboard/settings/workspace/ws-1/integrations/conn-1?code=python&state=open",
    "https://app.example.test/dashboard/settings/general?code=python&state=open",
    "https://app.example.test/auth/jwt/register?onboarding=1",
    "https://app.example.test/auth/jwt/register?onboardingtoken=1&step=2",
  ])("sends the ordinary page address %s unchanged", (href) => {
    expect(analyticsUrl(href)).toBe(href);
  });

  it("removes access and refresh from the support sign-in page address", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/sos?access=${CODE}&refresh=${CODE}`,
      ),
    ).toBe("https://app.example.test/sos");
    expect(analyticsUrl(`/SOS/?refresh=${CODE}&access=${CODE}&x=1`)).toBe(
      "/SOS/?x=1",
    );
  });

  it("cleans a hashbang route and a query inside a plain fragment", () => {
    expect(analyticsUrl(`https://app.example.test/#!/shared/${CODE}`)).toBe(
      "https://app.example.test/#!/shared/:token",
    );
    expect(
      analyticsUrl(`https://app.example.test/dashboard#tab?sso_token=${CODE}`),
    ).toBe("https://app.example.test/dashboard#tab");
    expect(
      analyticsUrl(
        `https://app.example.test/dashboard#tab?sso_token=${CODE}&view=grid`,
      ),
    ).toBe("https://app.example.test/dashboard#tab?view=grid");
  });

  it("removes a parameter fragment whose later value holds a question mark", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/dashboard#sso_token=${CODE}&next=/dashboard?tab=1`,
      ),
    ).toBe("https://app.example.test/dashboard");
  });

  it.each([
    "https://docs.example.test/reference/callback?code=python&state=open&c=3",
    "/dashboard/settings/callback?code=python&state=open",
  ])("keeps code and state on the other callback page %s", (href) => {
    expect(analyticsUrl(href)).toBe(href);
  });

  it("cleans a link that was percent-encoded twice inside a parameter", () => {
    const twice = encodeURIComponent(
      encodeURIComponent(`/shared/${CODE}?sso_token=${CODE}`),
    );
    const result = analyticsUrl(`/auth/jwt/login?returnTo=${twice}`);

    expect(result).not.toContain(CODE);
    expect(decodeURIComponent(decodeURIComponent(result))).toContain(
      "/shared/:token",
    );
  });

  it("drops a nested link value deeper than the cleaning limit", () => {
    let nested = `/shared/${CODE}`;
    for (let level = 0; level < 8; level += 1) {
      nested = `/auth/jwt/login?returnTo=${encodeURIComponent(nested)}`;
    }

    expect(analyticsUrl(nested)).not.toContain(CODE);
    expect(analyticsUrl(`https://app.example.test${nested}`)).not.toContain(
      CODE,
    );
  });

  it.each([
    "shared/platform",
    "auth/jwt/verify/a/b",
    "Synthetic Org ?sso_token=1",
    "notes#sso_token=x",
  ])("leaves the text %s that is not a URL unchanged", (text) => {
    expect(analyticsUrl(text)).toBe(text);
  });

  it("removes a fragment that carries a sign-in parameter", () => {
    expect(
      analyticsUrl(`https://app.example.test/dashboard#sso_token=${CODE}`),
    ).toBe("https://app.example.test/dashboard");
    expect(analyticsUrl("https://app.example.test/docs#section-2")).toBe(
      "https://app.example.test/docs#section-2",
    );
  });

  it("removes the token from the sign-in unlock page address", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/auth/jwt/unlock-account?token=${CODE}&lang=en`,
      ),
    ).toBe("https://app.example.test/auth/jwt/unlock-account?lang=en");
    expect(analyticsUrl(`/auth/jwt/unlock-account/?token=${CODE}`)).toBe(
      "/auth/jwt/unlock-account/",
    );
  });

  it("removes a two-factor challenge token from the query and the fragment", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/dashboard/develop?challenge_token=${CODE}&tab=runs`,
      ),
    ).toBe("https://app.example.test/dashboard/develop?tab=runs");
    expect(
      analyticsUrl(
        `https://app.example.test/dashboard/develop#requires_two_factor=true&challenge_token=${CODE}`,
      ),
    ).toBe("https://app.example.test/dashboard/develop");
  });

  it("reports a link carried in another parameter's value the same way", () => {
    const inner = encodeURIComponent(`/auth/jwt/verify/${USER}/${CODE}`);
    const result = analyticsUrl(`/auth/jwt/login?returnTo=${inner}`);

    expect(result).not.toContain(CODE);
    expect(new URLSearchParams(result.split("?")[1]).get("returnTo")).toBe(
      "/auth/jwt/verify/:uuid/:token",
    );
  });

  it("matches link paths written with percent-encoded letters", () => {
    expect(analyticsUrl(`https://app.example.test/%73hared/${CODE}`)).toBe(
      "https://app.example.test/shared/:token",
    );
    expect(analyticsUrl(`/auth/jwt/%76erify/${USER}/${CODE}`)).toBe(
      "/auth/jwt/verify/:uuid/:token",
    );
  });

  it("cleans a hash route's path and query", () => {
    expect(
      analyticsUrl(
        `https://app.example.test/#/dashboard?sso_token=${CODE}&tab=1`,
      ),
    ).toBe("https://app.example.test/#/dashboard?tab=1");
    expect(analyticsUrl(`https://app.example.test/#/shared/${CODE}`)).toBe(
      "https://app.example.test/#/shared/:token",
    );
  });

  it("cleans links nested in parameter values more than one level deep", () => {
    const inner = encodeURIComponent(`/shared/${CODE}`);
    const middle = encodeURIComponent(`/auth/jwt/login?returnTo=${inner}`);
    const sso = encodeURIComponent(`/dashboard?sso_token=${CODE}`);
    const middleSso = encodeURIComponent(`/auth/jwt/login?returnTo=${sso}`);

    expect(analyticsUrl(`/auth/jwt/login?returnTo=${middle}`)).not.toContain(
      CODE,
    );
    expect(
      analyticsUrl(`https://app.example.test/x?returnTo=${middleSso}`),
    ).not.toContain(CODE);
  });

  it.each([
    "https://app.example.test/dashboard/develop/dataset-1?tab=data&page=2",
    "https://docs.example.test/guide?step=3&q=a+b%20c",
    "/dashboard/develop",
    "/dashboard/develop?search=a%2Fb",
    "",
    "$direct",
  ])("returns the ordinary URL %s unchanged", (href) => {
    expect(analyticsUrl(href)).toBe(href);
  });

  it("returns values that are not strings unchanged", () => {
    expect(analyticsUrl(undefined)).toBeUndefined();
    expect(analyticsUrl(null)).toBeNull();
  });
});

describe("pageViewPath", () => {
  it("maps link paths to their route pattern and keeps other paths", () => {
    expect(pageViewPath(`/auth/jwt/verify/${USER}/${CODE}`)).toBe(
      "/auth/jwt/verify/:uuid/:token",
    );
    expect(pageViewPath("/dashboard/develop")).toBe("/dashboard/develop");
  });
});

describe("pageParamEntries", () => {
  it.each([
    ["/sos", ["support-sign-in"]],
    ["/auth/jwt/unlock-account", ["signin-unlock"]],
    ["/auth/jwt/unlock-account/x", []],
    ["/api/mcp/oauth/consent/", ["mcp-authorization"]],
    ["/Backend/SAML2_AUTH/complete/", ["sso-callback"]],
    ["/integrations/slack/callback/", ["connector-callback"]],
    ["/dashboard/settings/integrations", ["github-install-return"]],
    [
      "/dashboard/settings/workspace/ws-1/integrations/",
      ["github-install-return"],
    ],
    ["/dashboard/settings/integrations/conn-1", []],
    ["/dashboard/settings/workspace/ws-1/integrations/conn-1", []],
    ["/dashboard/settings/workspace/integrations", []],
    ["/dashboard/develop", []],
  ])("finds the page entries of %s", (pathname, ids) => {
    expect(pageParamEntries(pathname).map(({ id }) => id)).toEqual(ids);
  });
});

describe("isOneTimeParam", () => {
  it.each([
    "sso_token",
    "ID_TOKEN",
    "Id_Token",
    "onboarding_token",
    "onboarding_partner_token",
    "ONBOARDING_X",
  ])("is true for %s", (name) => {
    expect(isOneTimeParam(name)).toBe(true);
  });

  it.each([
    "onboarding",
    "onboardingtoken",
    "my_onboarding_token",
    "id_tokens",
    "token",
    "code",
    "state",
  ])("is false for %s", (name) => {
    expect(isOneTimeParam(name)).toBe(false);
  });
});

describe("ONE_TIME_SECRET_PARAMS", () => {
  it("names only parameters that are also removed from page addresses", () => {
    expect(ONE_TIME_SECRET_PARAMS.size).toBeGreaterThan(0);
    expect(
      [...ONE_TIME_SECRET_PARAMS].filter((name) => !ONE_TIME_PARAMS.has(name)),
    ).toEqual([]);
  });

  it("names the sign-in token parameters, the ID token included", () => {
    expect(
      [
        "sso_token",
        "access_token",
        "refresh_token",
        "id_token",
        "challenge_token",
      ].filter(
        (name) => !ONE_TIME_SECRET_PARAMS.has(name),
      ),
    ).toEqual([]);
  });
});
