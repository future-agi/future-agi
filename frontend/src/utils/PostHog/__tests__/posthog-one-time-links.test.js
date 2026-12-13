import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ONE_TIME_SECRET_PARAMS } from "src/utils/analytics-url";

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
  it("replaces only the codes in a dialog's invitation and sign-in links", async () => {
    const send = await beforeSend();
    const shown =
      `Share this invitation: ${APP}/auth/jwt/invitation/accept/${USER}/${CODE} ` +
      `or sign in at ${APP}/auth/jwt/login?auth=saml&sso_token=${CODE}&next=%2Fdashboard`;

    const sent = send(dialogClick(shown));

    expect(sent).toEqual(
      dialogClick(
        `Share this invitation: ${APP}/auth/jwt/invitation/accept/${USER}/[one-time-code] ` +
          `or sign in at ${APP}/auth/jwt/login?auth=saml&sso_token=[one-time-code]&next=%2Fdashboard`,
      ),
    );
    expect(JSON.stringify(sent)).not.toContain(CODE);
    expect(JSON.stringify(sent)).toContain(USER);
  });

  it.each([
    [
      "a verification path starting a word",
      `Reset link: /auth/jwt/verify/${USER}/${CODE}`,
      `Reset link: /auth/jwt/verify/${USER}/[one-time-code]`,
    ],
    [
      "a full set-password URL with a query",
      `${APP}/auth/jwt/invitation/set-password/${USER}/${CODE}?step=2`,
      `${APP}/auth/jwt/invitation/set-password/${USER}/[one-time-code]?step=2`,
    ],
    [
      "a host followed by a path",
      `Open app.example.test/auth/jwt/verify/${USER}/${CODE} to continue`,
      `Open app.example.test/auth/jwt/verify/${USER}/[one-time-code] to continue`,
    ],
    [
      "a link in double quotes",
      `Copy "${APP}/auth/jwt/invitation/accept/${USER}/${CODE}" and send it`,
      `Copy "${APP}/auth/jwt/invitation/accept/${USER}/[one-time-code]" and send it`,
    ],
    [
      "a link under a path prefix and in a hash route",
      `${APP}/console/auth/jwt/verify/${USER}/${CODE} ${APP}/#/auth/jwt/verify/${USER}/${CODE}`,
      `${APP}/console/auth/jwt/verify/${USER}/[one-time-code] ${APP}/#/auth/jwt/verify/${USER}/[one-time-code]`,
    ],
    [
      "a path in capitals",
      `/AUTH/JWT/INVITATION/ACCEPT/${USER}/${CODE}`,
      `/AUTH/JWT/INVITATION/ACCEPT/${USER}/[one-time-code]`,
    ],
    [
      "a path with percent-encoded letters",
      `${APP}/auth/jwt/%76erify/${USER}/${CODE} /auth/jwt/invitation/set%2Dpassword/${USER}/${CODE}`,
      `${APP}/auth/jwt/%76erify/${USER}/[one-time-code] /auth/jwt/invitation/set%2Dpassword/${USER}/[one-time-code]`,
    ],
    [
      "a percent-encoded URL",
      `https%3A%2F%2Fapp.example.test%2Fauth%2Fjwt%2Fverify%2F${USER}%2F${CODE}`,
      `https%3A%2F%2Fapp.example.test%2Fauth%2Fjwt%2Fverify%2F${USER}%2F[one-time-code]`,
    ],
    [
      "a path percent-encoded in a query value",
      `${APP}/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fverify%2F${USER}%2F${CODE}%3Ftab%3D1`,
      `${APP}/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fverify%2F${USER}%2F[one-time-code]%3Ftab%3D1`,
    ],
    [
      "a path percent-encoded twice in a query value",
      `${APP}/auth/jwt/login?next=%252Fauth%252Fjwt%252Finvitation%252Faccept%252F${USER}%252F${CODE}%2526x%253D1`,
      `${APP}/auth/jwt/login?next=%252Fauth%252Fjwt%252Finvitation%252Faccept%252F${USER}%252F[one-time-code]%2526x%253D1`,
    ],
  ])("replaces the code in %s", async (_form, shown, expected) => {
    const send = await beforeSend();

    const sent = send(dialogClick(shown));

    expect(sent).toEqual(dialogClick(expected));
    expect(JSON.stringify(sent)).not.toContain(CODE);
  });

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
      $selected_content: `Your link: ${APP}/auth/jwt/invitation/accept/${USER}/[one-time-code]`,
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
              label: `Verify at /auth/jwt/verify/${USER}/[one-time-code]`,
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
      `div:text="${`${APP}/auth/jwt/verify/${USER}/[one-time-code] `.repeat(2000)}"`,
    );
    expect(sent.properties.unfinished).toBe(unfinished);
    expect(sent.properties.encoded).toBe(encoded);
    expect(sent.properties.names).toBe(names);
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
      last_link: `${APP}/auth/jwt/verify/${USER}/[one-time-code]`,
      plan: "team",
    });

    send({ event: "$pageview", properties: {} });
    send({ event: "$pageview", properties: {} });

    expect(store.register).toHaveBeenCalledOnce();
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
