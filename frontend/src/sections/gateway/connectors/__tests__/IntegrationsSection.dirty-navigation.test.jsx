import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import {
  Link,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import { onPopBeforeRouter } from "src/utils/popBeforeRouter";
import IntegrationsSection from "../IntegrationsSection";
import {
  connected,
  connection,
  listOf,
  started,
} from "../__fixtures__/my-connections";
import {
  catalogWith,
  slateAccount,
  slateApp,
  slateProvider,
  slateServer,
  SLATE,
  SLATE_NAME,
  SLATE_REDIRECT_URI,
} from "../__fixtures__/sign-in";

const { api, alternative } = vi.hoisted(() => ({
  api: {},
  alternative: { recordNavigation: null },
}));
vi.mock("react-router-dom", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    useNavigate: () => {
      const navigate = original.useNavigate();
      if (!alternative.recordNavigation) return navigate;
      return (...args) => {
        alternative.recordNavigation(...args);
        return navigate(...args);
      };
    },
  };
});
vi.mock("../components/AppDetailDrawer", async (importOriginal) => {
  const { default: Drawer } = await importOriginal();
  function DrawerWithAlternative(props) {
    const { app, apps, onOpenApp } = props;
    const targetId = app?.id === SLATE ? "acme-docs" : SLATE;
    const target = apps?.find(({ id }) => id === targetId);
    return (
      <>
        <Drawer {...props} />
        {alternative.recordNavigation && app && target && (
          <button type="button" onClick={() => onOpenApp(target)}>
            View {target.name}
          </button>
        )}
      </>
    );
  }
  DrawerWithAlternative.propTypes = Drawer.propTypes;
  return { default: DrawerWithAlternative };
});
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.get(...args),
    post: (...args) => api.post(...args),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        connector_oauth_callback_v2: true,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8, currentOrganizationId: "org-a" }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../connect-flow", async (importOriginal) => ({
  ...(await importOriginal()),
  openSignIn: (...args) => api.openSignIn(...args),
}));

const OLD = "/dashboard/gateway/integrations";
const NEW = "/dashboard/gateway/connectors";
const PRIOR = "/dashboard/prior";
const KEY = "sk-test-synthetic-0001";
const SECRET = "synthetic-secret-0001";
const CLIENT = "synthetic-client-0001";
const BINDING = "synthetic-single-use-binding";
const OAUTH = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const CONFIGURED = {
  configured: true,
  mode: "per_user",
  registration: "manual",
  has_secret: true,
  gateway_synced: true,
  redirect_uri: SLATE_REDIRECT_URI,
};
const MARKER = { origin: "prior-console-page" };
const REVIEW = /^Discard your unsaved (OAuth |API key )?changes\?$/;
const FORMS = [
  {
    name: "OAuth",
    app: SLATE,
    label: "Client ID",
    value: CLIENT,
    title: "Discard your unsaved OAuth changes?",
  },
  {
    name: "API key",
    app: "acme-docs",
    label: "API key",
    value: KEY,
    title: "Discard your unsaved API key changes?",
  },
];

function LegacyAlias() {
  const { search, hash, state } = useLocation();
  return (
    <Navigate replace to={{ pathname: NEW, search, hash }} state={state} />
  );
}

function Shell({ arrival = NEW }) {
  const navigate = useNavigate();
  return (
    <>
      <Link to={PRIOR}>Another Console page</Link>
      <button
        type="button"
        onClick={() => {
          const { search, hash } = window.location;
          navigate(
            { pathname: OLD, search, hash },
            { replace: true, state: window.history.state.usr },
          );
        }}
      >
        Replace via legacy alias
      </button>
      <button
        type="button"
        onClick={() =>
          navigate(`${NEW}?app=acme-docs`, {
            replace: true,
            state: window.history.state.usr,
          })
        }
      >
        Switch drawer app
      </button>
      <Routes>
        <Route
          path={PRIOR}
          element={
            <Link to={arrival} state={MARKER}>
              Open old Connectors link
            </Link>
          }
        />
        <Route path={OLD} element={<LegacyAlias />} />
        <Route path={`${NEW}/*`} element={<IntegrationsSection />} />
      </Routes>
    </>
  );
}
Shell.propTypes = { arrival: PropTypes.string };

function mount(arrival) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <Shell arrival={arrival} />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

function seed({ verified = false, callback = false } = {}) {
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  provider.url_template = "https://{workspace}.example.test/mcp";
  provider.url_variables = [{ name: "workspace", default: "slate" }];
  api.config = callback
    ? CONFIGURED
    : { configured: false, redirect_uri: SLATE_REDIRECT_URI };
  const server = slateServer(
    verified
      ? {
          connected: true,
          accounts: [slateAccount({ label: "reader@example.test" })],
        }
      : {},
  );
  api.catalog = catalogWith(
    slateApp({ providers: [provider], servers: callback ? [server] : [] }),
  );
  api.accounts = listOf(
    callback ? [verified ? connected(SLATE) : connection(SLATE)] : [],
  );
}

beforeEach(() => {
  alternative.recordNavigation = null;
  window.history.pushState({ idx: 17, key: "prior", usr: null }, "", PRIOR);
  seed();
  api.get = vi.fn(async (url) => ({
    data:
      url === OAUTH
        ? { result: api.config }
        : url === "/agentcc/mcp/connect/"
          ? api.accounts
          : api.catalog,
  }));
  api.post = vi.fn(async () => {
    throw new Error("Unexpected write");
  });
  api.openSignIn = vi.fn();
});

async function open(form, { arrival, edit = true } = {}) {
  mount(arrival);
  await userEvent.click(
    screen.getByRole("link", { name: "Open old Connectors link" }),
  );
  await userEvent.click(await screen.findByTestId(`row-${form.app}`));
  const drawer = await screen.findByRole("dialog");
  await userEvent.click(
    await within(drawer).findByRole("button", {
      name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
    }),
  );
  const field = await within(drawer).findByLabelText(form.label);
  if (edit) fireEvent.change(field, { target: { value: form.value } });
  return { drawer, field };
}

function back() {
  act(() => window.history.back());
}

function beforeUnload() {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

async function review() {
  return screen.findByRole("dialog", { name: REVIEW });
}

async function dismiss(dialog, way = "Keep editing") {
  if (way === "Escape") await userEvent.keyboard("{Escape}");
  else if (way === "backdrop") await userEvent.click(dialog.parentElement);
  else await userEvent.click(within(dialog).getByRole("button", { name: way }));
  await waitFor(() =>
    expect(screen.queryByRole("dialog", { name: REVIEW })).toBeNull(),
  );
}

async function chooseDiscard() {
  await userEvent.click(
    within(await review()).getByRole("button", { name: "Discard changes" }),
  );
}

it.each(FORMS)(
  "$name draft survives native Back on the canonical route until explicit discard",
  async (form) => {
    const { drawer, field } = await open(form);
    const address = window.location.href;
    const state = window.history.state;
    const length = window.history.length;
    back();
    const dialog = await screen.findByRole("dialog", { name: form.title });
    await waitFor(() => expect(window.location.href).toBe(address));
    expect(
      within(dialog).getByRole("button", { name: "Keep editing" }),
    ).toHaveFocus();
    await dismiss(dialog);
    expect(field).toHaveValue(form.value);
    expect(drawer).toBeVisible();
    expect(window.history.state).toEqual(state);
    expect(
      JSON.stringify([window.history.state, window.location.href]),
    ).not.toContain(form.value);
    back();
    await chooseDiscard();
    await waitFor(() => expect(window.location.href).not.toBe(address));
    expect(window.location.pathname).toBe(NEW);
    expect(window.location.search).toBe("");
    expect(window.history.length).toBe(length);
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each(FORMS)(
  "$name draft survives a router replace, Escape and backdrop until explicit discard",
  async (form) => {
    const { field } = await open(form);
    const address = window.location.href;
    const length = window.history.length;
    const attempt = () =>
      fireEvent.click(screen.getByText("Replace via legacy alias"));
    for (const way of ["Keep editing", "Escape", "backdrop"]) {
      attempt();
      await dismiss(await review(), way);
      expect(field).toHaveValue(form.value);
      expect(window.location.href).toBe(address);
    }
    attempt();
    await chooseDiscard();
    await waitFor(() => expect(window.location.pathname).toBe(NEW));
    expect(window.location.search).toBe(`?app=${form.app}`);
    expect(window.history.length).toBe(length);
    await userEvent.click(
      await screen.findByRole("button", {
        name: /^(Continue with API key|Set up sign-in)$/,
      }),
    );
    expect(await screen.findByLabelText(form.label)).toHaveValue("");
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each([
  "header close",
  "drawer Escape",
  "category",
  "Console link",
  "another app",
])(
  "requires discard for %s and executes only the confirmed move",
  async (kind) => {
    const { drawer, field } = await open(FORMS[0]);
    const address = window.location.href;
    const scroll = field.closest("section").parentElement;
    scroll.scrollTop = 120;
    const attempt = async () => {
      if (kind === "drawer Escape") await userEvent.keyboard("{Escape}");
      else if (kind === "header close")
        await userEvent.click(
          within(drawer).getByRole("button", { name: "Back to Connectors" }),
        );
      else if (kind === "category")
        await userEvent.click(
          within(drawer).getByRole("button", {
            name: "Show Communication apps",
          }),
        );
      else
        fireEvent.click(
          screen.getByText(
            kind === "another app"
              ? "Switch drawer app"
              : "Another Console page",
          ),
        );
    };
    await attempt();
    const dialog = await review();
    expect(
      within(dialog).getByRole("button", { name: "Keep editing" }),
    ).toHaveFocus();
    await dismiss(dialog, "Escape");
    expect(window.location.href).toBe(address);
    expect(field).toHaveValue(CLIENT);
    expect(scroll.scrollTop).toBe(120);
    await attempt();
    await chooseDiscard();
    if (kind === "another app") {
      expect(
        await screen.findByRole("dialog", { name: "Acme Docs" }),
      ).toBeVisible();
      expect(window.location.search).toBe("?app=acme-docs");
    } else {
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(window.location.pathname).toBe(
        kind === "Console link" ? PRIOR : NEW,
      );
      expect(window.location.search).toBe(
        kind === "category" ? "?category=communication" : "",
      );
    }
    if (kind === "category")
      expect(screen.queryByTestId("row-acme-docs")).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each(FORMS)(
  "$name draft is reviewed before a suggested alternative requests navigation",
  async (form) => {
    const navigate = vi.fn();
    alternative.recordNavigation = navigate;
    const { field } = await open(form);
    const address = window.location.href;
    const target = form.app === SLATE ? "Acme Docs" : SLATE_NAME;
    const attempt = () => fireEvent.click(screen.getByText(`View ${target}`));
    navigate.mockClear();

    // Held apps don't normally offer setup. Exercise their onOpenApp callback
    // alongside a real draft, before the router's fallback guard can intervene.
    attempt();
    expect(navigate).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog", { name: form.title });
    expect(
      within(dialog).getByRole("button", { name: "Discard changes" }),
    ).toBeVisible();
    await dismiss(dialog);
    expect(field).toHaveValue(form.value);
    expect(window.location.href).toBe(address);

    attempt();
    await chooseDiscard();
    expect(await screen.findByRole("dialog", { name: target })).toBeVisible();
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(api.post).not.toHaveBeenCalled();
  },
);

it("keeps one review and the real Forward entry through repeated Back", async () => {
  // Register before the scoped guard so we can observe native traversals
  // without making them visible to the router under test.
  const entries = [];
  const record = () => entries.push(window.location.href);
  const stopRecording = onPopBeforeRouter(record);
  const { field } = await open(FORMS[0]);
  const address = window.location.href;
  const length = window.history.length;
  const state = window.history.state;
  try {
    back();
    const dialog = await review();
    await waitFor(() => expect(entries).toHaveLength(2));
    for (let i = 0; i < 3; i += 1) {
      back();
      await waitFor(() => expect(entries).toHaveLength(4 + 2 * i));
      expect(await review()).toBe(dialog);
    }
    expect(entries.filter((_, i) => i % 2 === 1)).toEqual(
      Array(4).fill(address),
    );
    await dismiss(dialog);
  } finally {
    stopRecording();
  }
  expect(window.location.href).toBe(address);
  expect(window.history.length).toBe(length);
  expect(field).toHaveValue(CLIENT);
  back();
  await chooseDiscard();
  // Wait for the discarded drawer to close, not just for native history to
  // update the address while the dialog still owns focus during its exit.
  await waitFor(() => expect(window.location.search).toBe(""));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  act(() => window.history.forward());
  await waitFor(() => expect(window.location.href).toBe(address));
  const reopened = within(await screen.findByRole("dialog"));
  await userEvent.click(
    await reopened.findByRole("button", { name: "Set up sign-in" }),
  );
  expect(await reopened.findByLabelText("Client ID")).toHaveValue("");
  expect(window.history.state).toEqual(state);
  expect(window.history.length).toBe(length);
  expect(api.post).not.toHaveBeenCalled();
});

it.each(["refused", "lost response", "unconfirmed response", "confirmed"])(
  "clears dirty only on a confirmed OAuth save: %s",
  async (result) => {
    const { drawer } = await open(FORMS[0]);
    const secret = within(drawer).getByLabelText("Client secret");
    fireEvent.change(secret, { target: { value: SECRET } });
    expect(beforeUnload()).toBe(true);
    api.post.mockImplementationOnce(async () => {
      if (result === "refused")
        throw Object.assign(new Error(), { code: "manual_client_unavailable" });
      if (result === "lost response") throw new Error("No response");
      if (result === "unconfirmed response")
        return { data: { result: { configured: false } } };
      api.config = CONFIGURED;
      return { data: { result: CONFIGURED } };
    });
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Save OAuth app" }),
    );
    if (result === "confirmed") {
      await within(drawer).findByText(/OAuth app configured/);
      await waitFor(() => expect(beforeUnload()).toBe(false));
      back();
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    } else {
      await within(drawer).findByText(
        result === "refused"
          ? "OAuth app not saved."
          : "We couldn't confirm whether the OAuth app was saved. Check again before saving.",
      );
      expect(beforeUnload()).toBe(true);
      back();
      await dismiss(await review());
      if (result !== "refused") {
        expect(within(drawer).queryByLabelText("Client secret")).toBeNull();
        await userEvent.click(
          within(drawer).getByRole("button", { name: "Check again" }),
        );
      }
      expect(await within(drawer).findByLabelText("Client ID")).toHaveValue(
        CLIENT,
      );
      // The write-only secret is explicitly cleared on a save attempt.
      expect(within(drawer).getByLabelText("Client secret")).toHaveValue("");
      expect(screen.queryByText(/OAuth app (saved|configured)/)).toBeNull();
    }
    expect(api.post).toHaveBeenCalledTimes(1);
  },
);

it("maintains native unload protection through discovery and registration review until discard", async () => {
  const { drawer } = await open(FORMS[0], { edit: false });
  expect(beforeUnload()).toBe(false);
  await userEvent.click(
    within(drawer).getByRole("radio", { name: /automatically/ }),
  );
  expect(beforeUnload()).toBe(true);
  api.post.mockResolvedValue({
    data: {
      result: {
        dcr_supported: true,
        registration_host: "register.example.test",
      },
    },
  });
  const setup = within(drawer)
    .getByRole("heading", { name: "Set up sign-in" })
    .closest("section");
  await userEvent.click(
    within(setup).getByRole("button", { name: "Advanced" }),
  );
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Test discovery" }),
  );
  await within(drawer).findByText(/We found the sign-in settings/);
  expect(beforeUnload()).toBe(true);
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Review registration" }),
  );
  const registration = await screen.findByRole("dialog", {
    name: "Review automatic registration",
  });
  expect(beforeUnload()).toBe(true);
  await userEvent.click(
    within(registration).getByRole("button", { name: "Cancel" }),
  );
  back();
  await chooseDiscard();
  await waitFor(() => expect(window.location.search).toBe(""));
  expect(beforeUnload()).toBe(false);
  expect(api.post.mock.calls.map(([url]) => url)).toEqual([
    `${OAUTH}discovery/`,
    `${OAUTH}discovery/`,
  ]);
});

it.each([
  "registration",
  "account mode",
  "URL variable",
  "client ID",
  "secret",
])(
  "detects one changed OAuth field and its exact reversion: %s",
  async (kind) => {
    const { drawer } = await open(FORMS[0], { edit: false });
    const click = (name) =>
      userEvent.click(within(drawer).getByRole("radio", { name }));
    const change = (label, value) =>
      fireEvent.change(within(drawer).getByLabelText(label), {
        target: { value },
      });
    const close = () =>
      userEvent.click(
        within(drawer).getByRole("button", { name: "Back to Connectors" }),
      );
    const edits = {
      registration: [
        () => click(/automatically/),
        () => click(/organization's own OAuth app/),
      ],
      "account mode": [
        () => click("Shared account"),
        () => click("Per-user accounts"),
      ],
      "URL variable": [
        () => change("workspace", "different"),
        () => change("workspace", ""),
      ],
      "client ID": [
        () => change("Client ID", CLIENT),
        () => change("Client ID", ""),
      ],
      secret: [
        () => change("Client secret", SECRET),
        () => change("Client secret", ""),
      ],
    };
    await edits[kind][0]();
    await close();
    await dismiss(await review());
    await edits[kind][1]();
    expect(beforeUnload()).toBe(false);
    await close();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.post).not.toHaveBeenCalled();
  },
);

async function arrive(query) {
  const mounted = mount(`${OLD}?${query}#apps`);
  await userEvent.click(
    screen.getByRole("link", { name: "Open old Connectors link" }),
  );
  return {
    ...mounted,
    drawer: await screen.findByRole("dialog", { name: SLATE_NAME }),
  };
}

it("preserves alias query, hash and location state, then returns through one catalog list", async () => {
  const query = "q=Slate%20Mail&category=email&auth=oauth&view=all";
  const initialLength = window.history.length;
  const { drawer } = await arrive(`${query}&app=${SLATE}`);
  expect(window.location.pathname).toBe(NEW);
  expect(window.location.search).toBe(`?${query}&app=${SLATE}`);
  expect(window.location.hash).toBe("#apps");
  expect(window.history.state.usr).toMatchObject(MARKER);
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Back to Connectors" }),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(new URLSearchParams(window.location.search)).toEqual(
    new URLSearchParams(query),
  );
  expect(window.location.hash).toBe("#apps");
  expect(window.history.state.usr).toEqual(MARKER);
  expect(window.history.length).toBe(initialLength + 2);
  back();
  await waitFor(() => expect(window.location.pathname).toBe(PRIOR));
  expect(api.post).not.toHaveBeenCalled();
});

it.each([true, false])(
  "spends legacy callback inputs without starting sign-in (verified: %s)",
  async (verified) => {
    seed({ verified, callback: true });
    const safe = `app=${SLATE}&q=Slate&category=email&view=all&connect=${SLATE}`;
    const { drawer, unmount } = await arrive(
      `${safe}&binding=${BINDING}&signin=connected`,
    );
    await waitFor(() => expect(window.location.search).toBe(`?${safe}`));
    expect(window.location.hash).toBe("#apps");
    expect(window.history.state.usr).toMatchObject(MARKER);
    if (verified) {
      const accounts = await within(drawer).findByRole("region", {
        name: "Accounts",
      });
      expect(
        await within(accounts).findByText("reader@example.test"),
      ).toBeVisible();
      expect(within(accounts).getByText("Account saved")).toBeVisible();
      expect(
        within(drawer).getAllByText(
          "We haven't checked whether agents can use this account.",
        ),
      ).not.toHaveLength(0);
    } else {
      expect(
        await within(drawer).findByText(
          "We couldn't check whether your sign-in was saved.",
        ),
      ).toBeVisible();
      expect(within(drawer).queryByText("Account saved")).toBeNull();
      expect(
        within(drawer).queryByRole("button", {
          name: `Sign in to ${SLATE_NAME}`,
        }),
      ).toBeNull();
    }
    expect(within(drawer).queryByText(/^Signed in\b|^Connected$/)).toBeNull();
    unmount();
    mount();
    await screen.findByRole("dialog", { name: SLATE_NAME });
    expect(window.location.search).toBe(`?${safe}`);
    back();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(window.location.pathname).toBe(NEW);
    expect(new URLSearchParams(window.location.search).has("app")).toBe(false);
    act(() => window.history.forward());
    await screen.findByRole("dialog", { name: SLATE_NAME });
    expect(window.location.search).toBe(`?${safe}`);
    expect(api.post).not.toHaveBeenCalled();
    expect(api.openSignIn).not.toHaveBeenCalled();
  },
);

it("retains a legacy landing binding for exactly one explicit Connect after consuming the callback outcome", async () => {
  seed({ callback: true });
  const safe = `app=${SLATE}&connect=${SLATE}&q=Slate`;
  const { drawer } = await arrive(`${safe}&binding=${BINDING}&signin=denied`);
  await within(drawer).findByText(
    "This sign-in did not finish. It did not connect a new account.",
  );
  await waitFor(() => expect(window.location.search).toBe(`?${safe}`));
  expect(window.location.hash).toBe("#apps");
  expect(api.post).not.toHaveBeenCalled();
  api.post.mockRejectedValueOnce(
    Object.assign(new Error("Binding spent"), { code: "binding_mismatch" }),
  );
  api.post.mockResolvedValue({ data: started() });
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Back to Connectors" }),
  );
  const connect = await screen.findByRole("button", {
    name: `Connect your account on ${SLATE_NAME}`,
  });
  await userEvent.click(connect);
  await waitFor(() => expect(connect).toBeEnabled());
  expect(api.openSignIn).not.toHaveBeenCalled();
  await userEvent.click(connect);
  await userEvent.click(
    await screen.findByRole("button", { name: "Continue" }),
  );
  await waitFor(() => expect(api.openSignIn).toHaveBeenCalledTimes(1));
  expect(api.post.mock.calls.map(([, body]) => body?.binding)).toEqual([
    BINDING,
    undefined,
  ]);
});
