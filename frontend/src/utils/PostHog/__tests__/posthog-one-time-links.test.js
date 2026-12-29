import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  analyticsUrl,
  MAX_DEPTH,
  ONE_TIME_PARAM_PREFIXES,
  ONE_TIME_PARAMS,
  ONE_TIME_SECRET_PARAMS,
  PAGE_PARAMS,
} from "src/utils/analytics-url";

const mocks = vi.hoisted(() => ({
  posthog: { init: vi.fn() },
  logger: { debug: vi.fn(), error: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "test",
  POSTHOG_KEY: "phc_test",
  POSTHOG_HOST: "https://posthog.example.test",
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

const APP = "https://app.example.test";
const USER = "synthetic-user-5d21";
const CODE = "synthetic-link-code-8e4b";

// The module remembers that it initialized, so each test loads a fresh copy.
const beforeSend = async () => {
  const { initPostHog } = await import("../posthog");
  initPostHog();
  return mocks.posthog.init.mock.calls[0][1].before_send;
};

// The element chain as posthog-js writes it: each element's tag and classes,
// then its attributes in key order as key="value", with a double quote inside
// a value written as \". Elements are joined with ";".
const elementsChain = (text) => {
  const value = text.replace(/"/g, '\\"');
  return (
    `p.MuiTypography-root:attr__aria-label="${value}"attr__title="${value}"` +
    `nth-child="1"nth-of-type="1"text="${value}";` +
    'div.MuiDialog-paper:attr__role="dialog"nth-child="2"nth-of-type="1"'
  );
};

// A click on text in a dialog, as autocapture reports it: the text, the
// clicked element's attributes and the chain of elements up to the dialog.
const dialogClick = (text) => ({
  event: "$autocapture",
  properties: {
    $event_type: "click",
    $el_text: text,
    $elements: [
      {
        tag_name: "p",
        $el_text: text,
        "attr__aria-label": text,
        attr__title: text,
        nth_child: 1,
        nth_of_type: 1,
      },
      { tag_name: "div", attr__role: "dialog", nth_child: 2, nth_of_type: 1 },
    ],
    $elements_chain: elementsChain(text),
  },
});

beforeEach(() => {
  vi.resetModules();
  mocks.posthog.init.mockReset();
  mocks.logger.debug.mockReset();
  mocks.logger.error.mockReset();
});

describe("PostHog one-time link codes in event text", () => {
  it("replaces all parameter segments in a dialog's invitation and sign-in links", async () => {
    const send = await beforeSend();
    const shown =
      `Share this invitation: ${APP}/auth/jwt/invitation/accept/${USER}/${CODE} ` +
      `or sign in at ${APP}/auth/jwt/login?auth=saml&sso_token=${CODE}&next=%2Fdashboard`;

    const sent = send(dialogClick(shown));

    expect(sent).toEqual(
      dialogClick(
        `Share this invitation: ${APP}/auth/jwt/invitation/accept/[one-time-code]/[one-time-code] ` +
          `or sign in at ${APP}/auth/jwt/login?auth=saml&sso_token=[one-time-code]&next=%2Fdashboard`,
      ),
    );
    expect(JSON.stringify(sent)).not.toContain(CODE);
    expect(JSON.stringify(sent)).not.toContain(USER);
  });

  it.each([
    [
      "a verification path starting a word",
      `Reset link: /auth/jwt/verify/${USER}/${CODE}`,
      "Reset link: /auth/jwt/verify/[one-time-code]/[one-time-code]",
    ],
    [
      "a full set-password URL with a query",
      `${APP}/auth/jwt/invitation/set-password/${USER}/${CODE}?step=2`,
      `${APP}/auth/jwt/invitation/set-password/[one-time-code]/[one-time-code]?step=2`,
    ],
    [
      "a host followed by a path",
      `Open app.example.test/auth/jwt/verify/${USER}/${CODE} to continue`,
      "Open app.example.test/auth/jwt/verify/[one-time-code]/[one-time-code] to continue",
    ],
    [
      "a link in double quotes",
      `Copy "${APP}/auth/jwt/invitation/accept/${USER}/${CODE}" and send it`,
      `Copy "${APP}/auth/jwt/invitation/accept/[one-time-code]/[one-time-code]" and send it`,
    ],
    [
      "a link under a path prefix and in a hash route",
      `${APP}/console/auth/jwt/verify/${USER}/${CODE} ${APP}/#/auth/jwt/verify/${USER}/${CODE}`,
      `${APP}/console/auth/jwt/verify/[one-time-code]/[one-time-code] ${APP}/#/auth/jwt/verify/[one-time-code]/[one-time-code]`,
    ],
    [
      "a path in capitals",
      `/AUTH/JWT/INVITATION/ACCEPT/${USER}/${CODE}`,
      "/AUTH/JWT/INVITATION/ACCEPT/[one-time-code]/[one-time-code]",
    ],
    [
      "a path with percent-encoded letters",
      `${APP}/auth/jwt/%76erify/${USER}/${CODE} /auth/jwt/invitation/set%2Dpassword/${USER}/${CODE}`,
      `${APP}/auth/jwt/%76erify/[one-time-code]/[one-time-code] /auth/jwt/invitation/set%2Dpassword/[one-time-code]/[one-time-code]`,
    ],
    [
      "a percent-encoded URL",
      `https%3A%2F%2Fapp.example.test%2Fauth%2Fjwt%2Fverify%2F${USER}%2F${CODE}`,
      "https%3A%2F%2Fapp.example.test%2Fauth%2Fjwt%2Fverify%2F[one-time-code]%2F[one-time-code]",
    ],
    [
      "a path percent-encoded in a query value",
      `${APP}/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fverify%2F${USER}%2F${CODE}%3Ftab%3D1`,
      `${APP}/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fverify%2F[one-time-code]%2F[one-time-code]%3Ftab%3D1`,
    ],
    [
      "a path percent-encoded twice in a query value",
      `${APP}/auth/jwt/login?next=%252Fauth%252Fjwt%252Finvitation%252Faccept%252F${USER}%252F${CODE}%2526x%253D1`,
      `${APP}/auth/jwt/login?next=%252Fauth%252Fjwt%252Finvitation%252Faccept%252F[one-time-code]%252F[one-time-code]%2526x%253D1`,
    ],
  ])("replaces the code in %s", async (_form, shown, expected) => {
    const send = await beforeSend();

    const sent = send(dialogClick(shown));

    expect(sent).toEqual(dialogClick(expected));
    expect(JSON.stringify(sent)).not.toContain(CODE);
    expect(JSON.stringify(sent)).not.toContain(USER);
  });

  it.each([
    [
      "verify route",
      "/auth/jwt/verify",
      "YjY0dXNlcklkU2VnbWVudFdpdGhGb3J0eUVpZ2h0Q2hhcnMx",
      "d6f8a2-short15k",
    ],
    [
      "invitation accept route",
      "/auth/jwt/invitation/accept",
      "YjY0dXNlcklkU2VnbWVudFdpdGhGb3J0eUVpZ2h0Q2hhcnMy",
      "gAAAAABnSyntheticValue_x-Yz0123456789abcdef==",
    ],
    [
      "invitation set-password route",
      "/auth/jwt/invitation/set-password",
      "YjY0dXNlcklkU2VnbWVudFdpdGhGb3J0eUVpZ2h0Q2hhcnMz",
      "gAAAAABnSyntheticValue_x-Yz0123456789abcdef=",
    ],
  ])(
    "normalizes both segments in $pathname and $current_url on %s",
    async (_label, prefix, firstSegment, secondSegment) => {
      const send = await beforeSend();
      const rawPath = `${prefix}/${firstSegment}/${secondSegment}`;
      const expectedPath = `${prefix}/[one-time-code]/[one-time-code]`;

      const sent = send({
        event: "$pageview",
        properties: {
          $pathname: rawPath,
          $current_url: `${APP}${rawPath}`,
        },
      });

      expect(sent.properties.$pathname).toBe(expectedPath);
      expect(sent.properties.$current_url).toBe(`${APP}${expectedPath}`);
      expect(JSON.stringify(sent)).not.toContain(firstSegment);
      expect(JSON.stringify(sent)).not.toContain(secondSegment);
      expect(send(sent)).toEqual(sent);
    },
  );

  it.each([...ONE_TIME_SECRET_PARAMS, "SAMLResponse", "RelayState"])(
    "replaces the value of the %s parameter in a link and keeps the others",
    async (name) => {
      const send = await beforeSend();

      const sent = send(
        dialogClick(
          `Callback: ${APP}/dashboard/develop?tab=all&${name}=${CODE}&page=2`,
        ),
      );

      expect(sent).toEqual(
        dialogClick(
          `Callback: ${APP}/dashboard/develop?tab=all&${name}=[one-time-code]&page=2`,
        ),
      );
    },
  );

  it("replaces the ID token in a page address and keeps the other values", async () => {
    const send = await beforeSend();

    const sent = send({
      event: "$pageview",
      properties: {
        $current_url: `${APP}/auth/jwt/login#id_token=${CODE}&state=open`,
      },
    });

    expect(sent.properties.$current_url).toBe(
      `${APP}/auth/jwt/login#id_token=[one-time-code]&state=open`,
    );
  });

  it.each([
    "onboarding_partner_token",
    "Onboarding_Azure_Code",
    "ONBOARDING_AWS_TOKEN",
    "%6Fnboarding%5Fpartner_token",
  ])(
    "replaces the value of the %s parameter in text and in page URLs",
    async (name) => {
      const send = await beforeSend();
      const url = `${APP}/auth/jwt/register?step=2&${name}=${CODE}&plan=team`;
      const replaced = url.replace(CODE, "[one-time-code]");

      expect(
        send({
          event: "$pageview",
          properties: { $current_url: url, $referrer: url },
        }),
      ).toEqual({
        event: "$pageview",
        properties: { $current_url: replaced, $referrer: replaced },
      });
      expect(send(dialogClick(`Sign up at ${url} today`))).toEqual(
        dialogClick(`Sign up at ${replaced} today`),
      );
    },
  );

  it.each(["is_new_user", "code_challenge", "SAMLRequest"])(
    "sends the value of the %s parameter unchanged in page URLs and element text",
    async (name) => {
      const send = await beforeSend();
      const url = `${APP}/dashboard/develop?tab=all&${name}=${CODE}&page=2`;
      const pageview = {
        event: "$pageview",
        properties: { $current_url: url, $referrer: url },
      };
      const click = dialogClick(`Callback: ${url}`);

      expect(send(pageview)).toEqual(pageview);
      expect(send(click)).toEqual(click);
    },
  );

  it.each([
    [
      "first in the query",
      `${APP}/?sso_token=${CODE}&next=%2Fdashboard`,
      `${APP}/?sso_token=[one-time-code]&next=%2Fdashboard`,
    ],
    [
      "in a fragment",
      `${APP}/dashboard#access_token=${CODE}&state=open`,
      `${APP}/dashboard#access_token=[one-time-code]&state=open`,
    ],
    [
      "that holds /, + and =",
      `${APP}/saml2_auth/acs/?SAMLResponse=PHNhbWw6/UmVz+cG9uc2U=&RelayState=${CODE}`,
      `${APP}/saml2_auth/acs/?SAMLResponse=[one-time-code]&RelayState=[one-time-code]`,
    ],
    [
      "under a percent-encoded name",
      `${APP}/?%73so_token=${CODE}`,
      `${APP}/?%73so_token=[one-time-code]`,
    ],
    [
      "percent-encoded in a query value",
      `${APP}/auth/jwt/login?returnTo=%2Fdashboard%3Fsso_token%3D${CODE}%26tab%3D1`,
      `${APP}/auth/jwt/login?returnTo=%2Fdashboard%3Fsso_token%3D[one-time-code]%26tab%3D1`,
    ],
    [
      "percent-encoded twice in a query value",
      `${APP}/auth/jwt/login?next=%252Fdashboard%253Faccess_token%253D${CODE}%2526tab%253D1`,
      `${APP}/auth/jwt/login?next=%252Fdashboard%253Faccess_token%253D[one-time-code]%2526tab%253D1`,
    ],
    [
      "in a path on its own",
      `Continue at /auth/jwt/login?auth=saml&sso_token=${CODE}`,
      `Continue at /auth/jwt/login?auth=saml&sso_token=[one-time-code]`,
    ],
  ])(
    "replaces a one-time parameter value %s",
    async (_form, shown, expected) => {
      const send = await beforeSend();

      const sent = send(dialogClick(shown));

      expect(sent).toEqual(dialogClick(expected));
      expect(JSON.stringify(sent)).not.toContain(CODE);
    },
  );

  it.each([
    `${APP}/dashboard/develop?page=2&tab=all`,
    `${APP}/dashboard/develop?code=python&state=open`,
    `${APP}/dashboard?grant_type=refresh_token&page=2`,
    `${APP}/dashboard?my_sso_token=1&sso_tokens=2&sso_token`,
    `${APP}/auth/jwt/register?my_onboarding_token=1&onboarding=2&onboardingtoken=3`,
    "Open /auth/jwt/login, /auth/jwt/verify or /shared to continue",
    `Your link starts with /auth/jwt/verify/${USER}`,
    "Files in app.example.test/shared-files/report",
    "The sso_token parameter is described in the guide",
    "Docs: https://docs.example.test/guide#access-tokens",
  ])("leaves the text %s unchanged", async (text) => {
    const send = await beforeSend();
    const event = dialogClick(text);

    expect(send(event)).toEqual(event);
  });

  it("keeps the shared-link placeholder for a shared link in element text", async () => {
    const send = await beforeSend();

    const sent = send(
      dialogClick(`Anyone with ${APP}/shared/${CODE}?view=trace can view`),
    );

    expect(sent).toEqual(
      dialogClick(`Anyone with ${APP}/shared/[shared-link]?view=trace can view`),
    );
  });

  it("replaces the codes in copied text", async () => {
    const send = await beforeSend();

    const sent = send({
      event: "$copy_autocapture",
      properties: {
        $copy_type: "copy",
        $selected_content: `Your link: ${APP}/auth/jwt/invitation/accept/${USER}/${CODE}`,
      },
    });

    expect(sent.properties).toEqual({
      $copy_type: "copy",
      $selected_content: `Your link: ${APP}/auth/jwt/invitation/accept/[one-time-code]/[one-time-code]`,
    });
  });

  it("passes numbers, flags and null on and replaces codes in nested values", async () => {
    const send = await beforeSend();

    const sent = send({
      event: "invite_link_copied",
      properties: {
        count: 3,
        copied: true,
        note: null,
        links: {
          rows: [
            { label: `Verify at /auth/jwt/verify/${USER}/${CODE}`, size: 2 },
          ],
        },
      },
      $set: { last_invite: `${APP}/?sso_token=${CODE}` },
    });

    expect(sent).toEqual({
      event: "invite_link_copied",
      properties: {
        count: 3,
        copied: true,
        note: null,
        links: {
          rows: [
            {
              label: "Verify at /auth/jwt/verify/[one-time-code]/[one-time-code]",
              size: 2,
            },
          ],
        },
      },
      $set: { last_invite: `${APP}/?sso_token=[one-time-code]` },
    });
  });

  it("replaces every link in a long element chain and keeps long text without one whole", async () => {
    const send = await beforeSend();
    const links = `${APP}/auth/jwt/verify/${USER}/${CODE} `.repeat(2000);
    const unfinished = `/auth/jwt/verify/${"x".repeat(50000)}`;
    const encoded = `%${"25".repeat(50000)}`;
    const names = "?sso_token".repeat(10000);

    const sent = send({
      event: "$autocapture",
      properties: {
        $elements_chain: `div:text="${links}"`,
        unfinished,
        encoded,
        names,
      },
    });

    expect(sent.properties.$elements_chain).toBe(
      `div:text="${`${APP}/auth/jwt/verify/[one-time-code]/[one-time-code] `.repeat(2000)}"`,
    );
    expect(sent.properties.unfinished).toBe(unfinished);
    expect(sent.properties.encoded).toBe(encoded);
    expect(sent.properties.names).toBe(names);
  });

  it("reads long text with many onboarding_ names and a long page URL once", async () => {
    const send = await beforeSend();
    const names = "?onboarding_x".repeat(10000);
    const encoded = `?onboarding_${"%2525".repeat(20000)}`;
    const page = `${APP}/mcp/authorize?${"a=1&".repeat(20000)}state=${CODE}`;
    const returns = `${APP}/auth/jwt/login?${"r=%2Fmcp%2Fauthorize%3Frequest_id%3D1&".repeat(5000)}`;

    const sent = send({
      event: "$autocapture",
      properties: { names, encoded, $current_url: page, $referrer: returns },
    });

    expect(sent.properties).toEqual({
      names,
      encoded,
      $current_url: page.replace(CODE, "[one-time-code]"),
      $referrer: returns.replaceAll("%3D1&", "%3D[one-time-code]&"),
    });
  });
});

describe("PostHog page URLs with the page's own one-time values", () => {
  it.each([
    [
      "an MCP OAuth route",
      `${APP}/mcp/oauth/approve-info/?request_id=${CODE}&lang=en`,
    ],
    [
      "an MCP OAuth route under a path prefix",
      `https://api.example.test/api/mcp/oauth/token/?code=${CODE}&state=${CODE}&lang=en`,
    ],
    [
      "the MCP authorization page",
      `${APP}/mcp/authorize?request_id=${CODE}&client_id=client-1&state=${CODE}`,
    ],
    [
      "the MCP authorization page under a path prefix",
      `${APP}/console/mcp/authorize?request_id=${CODE}&client_id=client-1`,
    ],
    [
      "a sign-in callback",
      `https://api.example.test/saml2_auth/complete/?token=${CODE}&c=${CODE}&lang=en`,
    ],
    [
      "a sign-in callback fragment",
      `${APP}/saml2_auth/auth/callback/#code=${CODE}&state=${CODE}`,
    ],
    [
      "the GitHub install return",
      `${APP}/dashboard/settings/integrations?github=complete&state=${CODE}&setup_action=install&code=${CODE}&installation_id=42`,
    ],
    [
      "the workspace GitHub install return",
      `${APP}/dashboard/settings/workspace/ws-1/integrations/?github=complete&STATE=${CODE}`,
    ],
  ])(
    "replaces the values on %s in every page URL property",
    async (_page, url) => {
      const send = await beforeSend();
      const replaced = url.replaceAll(CODE, "[one-time-code]");
      const { pathname } = new URL(url);

      const sent = send({
        event: "$pageview",
        properties: {
          $current_url: url,
          $referrer: url,
          $pathname: pathname,
          $set_once: { $initial_current_url: url, $initial_referrer: url },
        },
        $set: { $current_url: url },
      });

      expect(sent).toEqual({
        event: "$pageview",
        properties: {
          $current_url: replaced,
          $referrer: replaced,
          $pathname: pathname,
          $set_once: {
            $initial_current_url: replaced,
            $initial_referrer: replaced,
          },
        },
        $set: { $current_url: replaced },
      });
      expect(JSON.stringify(sent)).not.toContain(CODE);
    },
  );

  it.each([
    `${APP}/dashboard/develop?state=open&code=python`,
    `${APP}/dashboard/gateway/logs?request_id=req-1&page=2`,
    `${APP}/dashboard/usage?token=input&c=3`,
    `${APP}/dashboard/settings/integrations/conn-1?code=python&state=open`,
    `${APP}/dashboard/settings/workspace/ws-1/integrations/conn-1?state=open`,
    `${APP}/mcp/authorize-help?request_id=req-1&state=open`,
    `${APP}/mcp/oauth/tokens?code=python`,
    "https://docs.example.test/reference/callback?code=python&state=open",
  ])("sends the ordinary page URL %s unchanged", async (url) => {
    const send = await beforeSend();
    const pageview = {
      event: "$pageview",
      properties: { $current_url: url, $referrer: url },
    };

    expect(send(pageview)).toEqual(pageview);
  });
});

describe("PostHog page URLs that hold another page's URL", () => {
  const sendUrl = async (url) => {
    const send = await beforeSend();
    return send({
      event: "$pageview",
      properties: { $current_url: url, $referrer: url },
    }).properties;
  };
  const encoded = (url) => encodeURIComponent(url);

  // The sign-in return the login and invitation pages receive
  // (jwt-login-return-path.test.jsx).
  it.each([
    ["/auth/jwt/login", "/auth/jwt/login"],
    [
      "/auth/jwt/invitation/accept/id/example",
      "/auth/jwt/invitation/accept/[one-time-code]/[one-time-code]",
    ],
  ])(
    "masks request_id in the return to the MCP authorization page on %s",
    async (path, sentPath) => {
      const returnTo = "/mcp/authorize?request_id=x";
      const url = `${APP}${path}?returnTo=${encodeURIComponent(returnTo)}`;
      const expected =
        `${APP}${sentPath}` +
        "?returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3D[one-time-code]";

      expect(await sendUrl(url)).toEqual({
        $current_url: expected,
        $referrer: expected,
      });
    },
  );

  it.each([
    [
      "encoded twice",
      `${APP}/auth/jwt/login?next=${encoded(encoded(`/mcp/oauth/approve-info/?request_id=${CODE}&lang=en`))}`,
    ],
    [
      "beside other values",
      `${APP}/auth/jwt/login?tab=1&returnTo=${encoded(`/api/mcp/oauth/token/?code=${CODE}&state=${CODE}`)}&lang=en`,
    ],
    [
      "written as it is",
      `${APP}/auth/jwt/login?returnTo=/console/mcp/authorize?request_id=${CODE}`,
    ],
    [
      "in a fragment",
      `${APP}/auth/jwt/login#returnTo=${encoded(`/dashboard/settings/integrations?github=complete&state=${CODE}`)}`,
    ],
    [
      "in a fragment's own query",
      `${APP}/auth/jwt/login#tab?returnTo=${encoded(`https://api.example.test/saml2_auth/complete/?token=${CODE}`)}`,
    ],
  ])(
    "masks the values of a return address %s and keeps its encoding",
    async (_form, url) => {
      const expected = url.replaceAll(CODE, "[one-time-code]");

      expect(await sendUrl(url)).toEqual({
        $current_url: expected,
        $referrer: expected,
      });
    },
  );

  it.each([
    `${APP}/auth/jwt/login?returnTo=${encodeURIComponent("/dashboard/develop?state=open&code=python")}`,
    `${APP}/auth/jwt/login?returnTo=${encodeURIComponent(encodeURIComponent("/dashboard/gateway/logs?request_id=req-1"))}`,
    `${APP}/auth/jwt/login?returnTo=${encodeURIComponent("/mcp/authorize-help?request_id=req-1")}`,
    `${APP}/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop&state=open`,
    `${APP}/dashboard/develop?note=${encodeURIComponent("request_id=req-1&state=open")}`,
  ])("sends the ordinary return address %s unchanged", async (url) => {
    expect(await sendUrl(url)).toEqual({ $current_url: url, $referrer: url });
  });

  it("masks request_id in a return address held by another return address", async () => {
    const inner = `/auth/jwt/login?returnTo=${encoded("/mcp/authorize?request_id=x")}`;
    const url = `${APP}/auth/jwt/login?returnTo=${encoded(inner)}`;
    expect(url.endsWith("%252Fauthorize%253Frequest_id%253Dx")).toBe(true);
    const expected = `${url.slice(0, -1)}[one-time-code]`;

    expect(await sendUrl(url)).toEqual({
      $current_url: expected,
      $referrer: expected,
    });
  });

  // `levels` sign-in pages, each returning to the next, then `last`.
  const returnChain = (levels, last) => {
    let url = last;
    for (let level = 0; level < levels; level += 1) {
      url = `/auth/jwt/login?returnTo=${encoded(url)}`;
    }
    return `${APP}${url}`;
  };
  const encodedTimes = (text, times) =>
    times ? encodedTimes(encoded(text), times - 1) : text;
  const consentPage = `/mcp/authorize?request_id=${CODE}`;

  it("masks the values of a page MAX_DEPTH return addresses down", async () => {
    const url = returnChain(MAX_DEPTH, consentPage);
    const expected = url.replace(CODE, "[one-time-code]");

    expect(await sendUrl(url)).toEqual({
      $current_url: expected,
      $referrer: expected,
    });
    // The address Mixpanel reports keeps that page too.
    expect(analyticsUrl(url)).toContain("authorize");
  });

  it("masks a return address deeper than MAX_DEPTH whole, as Mixpanel drops it", async () => {
    const url = returnChain(MAX_DEPTH + 1, consentPage);
    // The innermost return address, as the page MAX_DEPTH levels down holds it.
    const deepest = encodedTimes(consentPage, MAX_DEPTH + 1);
    const tail = `returnTo${encodedTimes("=", MAX_DEPTH)}${deepest}`;
    expect(url.endsWith(tail)).toBe(true);
    const expected = `${url.slice(0, -deepest.length)}[one-time-code]`;

    expect(await sendUrl(url)).toEqual({
      $current_url: expected,
      $referrer: expected,
    });
    expect(analyticsUrl(url)).not.toContain("authorize");
  });
});

describe("PostHog URLs inside element text and the element chain", () => {
  // The login page adds its own query to its sign-up links
  // (jwt-login-view.jsx), so a click on one records this link.
  const consentReturn = encodeURIComponent(`/mcp/authorize?request_id=${CODE}`);
  const signUp = `/auth/jwt/register?returnTo=${consentReturn}`;
  const signUpClick = (link) => ({
    event: "$autocapture",
    properties: {
      $event_type: "click",
      $el_text: "Sign up",
      $elements: [
        {
          tag_name: "a",
          $el_text: "Sign up",
          attr__href: link,
          nth_child: 2,
          nth_of_type: 1,
        },
      ],
      $elements_chain:
        `a.MuiLink-root:attr__href="${link}"href="${link}"nth-child="2"` +
        'nth-of-type="1"text="Sign up";div.MuiStack-root:nth-child="1"' +
        'nth-of-type="1"',
    },
  });

  it("masks request_id in the sign-up link a click on the login page records", async () => {
    const send = await beforeSend();

    const sent = send(signUpClick(signUp));

    expect(sent).toEqual(
      signUpClick(signUp.replace(CODE, "[one-time-code]")),
    );
    expect(JSON.stringify(sent)).not.toContain(CODE);
  });

  it.each([
    "/dashboard/develop?state=open&code=python",
    "/auth/jwt/register?returnTo=%2Fdashboard%2Fdevelop%3Fstate%3Dopen",
  ])("sends the ordinary link %s in the element chain unchanged", async (link) => {
    const send = await beforeSend();
    const click = signUpClick(link);

    expect(send(click)).toEqual(click);
  });

  it("masks the values of a page's link inside element text", async () => {
    const send = await beforeSend();
    const shown = (code) =>
      `Approve at ${APP}/mcp/authorize?request_id=${code}&client_id=c-1 ` +
      `or open /mcp/oauth/consent/?state=${code} here`;

    expect(send(dialogClick(shown(CODE)))).toEqual(
      dialogClick(shown("[one-time-code]")),
    );
  });

  it("reads long text with thousands of links once", async () => {
    const send = await beforeSend();
    const chain = Array.from(
      { length: 3000 },
      (_, index) => `a:attr__href="${signUp}"nth-child="${index}"`,
    ).join(";");
    const links = "= /a?b ".repeat(20000);
    const hrefs = 'href="?'.repeat(20000);
    const words = `=${"a".repeat(100000)}?`;

    const sent = send({
      event: "$autocapture",
      properties: { $elements_chain: chain, links, hrefs, words },
    });

    expect(sent.properties).toEqual({
      $elements_chain: chain.replaceAll(CODE, "[one-time-code]"),
      links,
      hrefs,
      words,
    });
  });
});

// One page of each PAGE_PARAMS entry, under a path prefix where it allows one.
const PAGE_SAMPLES = {
  "support-sign-in": "/sos",
  "signin-unlock": "/auth/jwt/unlock-account",
  "mcp-authorization": "/api/mcp/oauth/consent/",
  "sso-callback": "/backend/saml2_auth/complete/",
  "connector-callback": "/integrations/slack/callback/",
  "github-install-return": "/dashboard/settings/workspace/ws-1/integrations",
};

describe("PostHog one-time names from analytics-url.js", () => {
  const pageview = (url) => ({
    event: "$pageview",
    properties: { $current_url: url },
  });
  const secret = (name) => ONE_TIME_SECRET_PARAMS.has(name);
  const startsWithPrefix = (name) =>
    ONE_TIME_PARAM_PREFIXES.some((prefix) => name.startsWith(prefix));

  it("masks every exported secret name and prefix and no other one-time name", async () => {
    const send = await beforeSend();
    const sentUrl = (name) => {
      const url = `${APP}/dashboard?keep=1&${name}=${CODE}`;
      return send(pageview(url)).properties.$current_url;
    };
    const masked = [
      ...ONE_TIME_SECRET_PARAMS,
      ...ONE_TIME_PARAM_PREFIXES.map((prefix) => `${prefix}partner_token`),
    ];
    const kept = [
      ...[...ONE_TIME_PARAMS].filter((name) => !secret(name)),
      ...ONE_TIME_PARAM_PREFIXES.map((prefix) => prefix.slice(0, -1)),
      ...[...ONE_TIME_SECRET_PARAMS].map((name) => `x${name}`),
      ...[...ONE_TIME_SECRET_PARAMS]
        .filter((name) => !startsWithPrefix(name))
        .map((name) => `${name}x`),
    ];

    for (const name of masked) {
      expect(sentUrl(name)).toBe(
        `${APP}/dashboard?keep=1&${name}=[one-time-code]`,
      );
    }
    for (const name of kept) {
      expect(sentUrl(name)).toBe(`${APP}/dashboard?keep=1&${name}=${CODE}`);
    }
  });

  it.each(PAGE_PARAMS.map(({ id, params }) => [id, params]))(
    "masks exactly the %s page's own names, on that page only",
    async (id, params) => {
      const send = await beforeSend();
      const path = PAGE_SAMPLES[id];
      expect(path).toBeDefined();
      const query = params.map((name) => `${name}=${CODE}`).join("&");
      const onPage = `${APP}${path}?keep=1&${query}`;
      const elsewhere = `${APP}/dashboard/develop?keep=1&${query}`;

      expect(send(pageview(onPage))).toEqual(
        pageview(onPage.replaceAll(CODE, "[one-time-code]")),
      );
      expect(send(pageview(elsewhere))).toEqual(pageview(elsewhere));
    },
  );

  it("keeps no list of one-time names of its own", () => {
    const source = readFileSync(
      resolve(cwd(), "src/utils/PostHog/posthog.js"),
      "utf8",
    ).toLowerCase();
    const names = new Set([
      ...ONE_TIME_PARAMS,
      ...ONE_TIME_SECRET_PARAMS,
      ...ONE_TIME_PARAM_PREFIXES,
      ...PAGE_PARAMS.flatMap(({ params }) => params),
    ]);
    const quoted = (name) =>
      ['"', "'", "`"].some((quote) => source.includes(quote + name + quote));

    expect([...names].filter(quoted)).toEqual([]);
  });
});

describe("PostHog stored values with one-time link codes", () => {
  const storeWith = (props) => {
    mocks.posthog.persistence = {
      props,
      register: vi.fn((values) => Object.assign(props, values)),
    };
    return mocks.posthog.persistence;
  };

  afterEach(() => {
    delete mocks.posthog.persistence;
  });

  it("replaces the codes once and saves nothing for values already replaced", async () => {
    const store = storeWith({
      $initial_person_info: {
        r: "$direct",
        u: `${APP}/?sso_token=${CODE}&next=%2Fdashboard`,
      },
      $stored_person_properties: {
        last_link: `${APP}/auth/jwt/verify/${USER}/${CODE}`,
        plan: "team",
      },
    });

    const send = await beforeSend();

    expect(store.register).toHaveBeenCalledOnce();
    expect(store.props.$initial_person_info).toEqual({
      r: "$direct",
      u: `${APP}/?sso_token=[one-time-code]&next=%2Fdashboard`,
    });
    expect(store.props.$stored_person_properties).toEqual({
      last_link: `${APP}/auth/jwt/verify/[one-time-code]/[one-time-code]`,
      plan: "team",
    });

    send({ event: "$pageview", properties: {} });
    send({ event: "$pageview", properties: {} });

    expect(store.register).toHaveBeenCalledOnce();
  });

  it("replaces a page's own values in the stored first page", async () => {
    const page = `${APP}/dashboard/settings/integrations?github=complete`;
    const store = storeWith({
      $initial_person_info: { r: "$direct", u: `${page}&state=${CODE}` },
    });

    await beforeSend();

    expect(store.props.$initial_person_info).toEqual({
      r: "$direct",
      u: `${page}&state=[one-time-code]`,
    });
  });
});

describe("PostHog hash routes and bare host links", () => {
  it("masks page-scoped params inside hash routes and bare host text", async () => {
    const send = await beforeSend();
    const hashUrl = `${APP}/#/mcp/authorize?request_id=${CODE}&view=1`;
    const bareText = `Open app.example.test/mcp/authorize?request_id=${CODE} now`;
    const event = send({
      event: "$pageview",
      properties: {
        $current_url: hashUrl,
        note: bareText,
      },
    });
    expect(event.properties.$current_url).toBe(
      `${APP}/#/mcp/authorize?request_id=[one-time-code]&view=1`,
    );
    expect(event.properties.note).toBe(
      "Open app.example.test/mcp/authorize?request_id=[one-time-code] now",
    );
  });
});

describe("PostHog previewed document address filtering", () => {
  it("replaces previewed document URLs inside PostHog events", async () => {
    const { notePreviewedDocument, FILTERED_URL_MARKER } = await import(
      "src/utils/replay-link-events"
    );
    const send = await beforeSend();
    const docUrl = "https://files.example.test/doc/report.pdf?version=42";
    const close = notePreviewedDocument(docUrl);
    try {
      const event = send({
        event: "$pageview",
        properties: {
          $current_url: docUrl,
          viewer: `https://view.officeapps.live.com/op/embed.aspx?src=${encodeURIComponent(docUrl)}`,
        },
      });
      expect(event.properties.$current_url).toBe(FILTERED_URL_MARKER);
      expect(event.properties.viewer).toBe(
        `https://view.officeapps.live.com/op/embed.aspx?src=${FILTERED_URL_MARKER}`,
      );
    } finally {
      close();
    }
  });
});
