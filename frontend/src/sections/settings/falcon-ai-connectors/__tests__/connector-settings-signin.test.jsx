import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  act,
  within,
} from "src/utils/test-utils";

import { HOST_API } from "src/config-global";
import ConnectorSettingsPage from "../ConnectorSettingsPage";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch },
  endpoints: {
    falconAI: {
      connectors: "/falcon-ai/mcp-connectors/",
      connector: (id) => `/falcon-ai/mcp-connectors/${id}/`,
      connectorTools: (id) => `/falcon-ai/mcp-connectors/${id}/tools/`,
      connectorDiscover: (id) => `/falcon-ai/mcp-connectors/${id}/discover/`,
    },
  },
}));

// The callback page is served by the API host.
const API_ORIGIN = new URL(HOST_API, window.location.href).origin;
const AUTH_URL = "https://auth.example.test/authorize?x=1";
// Every attempt opens a window of its own name.
const POPUP_NAME = expect.stringMatching(/^falcon_oauth_[a-z0-9]+_\d+$/);
const AUTHENTICATE_URL = "/falcon-ai/mcp-connectors/conn-oauth/authenticate/";

const LIST_ROW = {
  id: "conn-oauth",
  name: "GitHub",
  server_url: "https://mcp.github.com/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_verified: false,
  tool_count: 0,
};

const DETAIL = { ...LIST_ROW, discovered_tools: [], enabled_tool_names: [] };

// What the callback page posts. `source` is the window it came from; jsdom
// only accepts real windows there, so it is set on the event afterwards.
const postCallback = async (source, data, origin = API_ORIGIN) => {
  const event = new MessageEvent("message", {
    data: { type: "falcon_oauth_callback", ...data },
    origin,
  });
  Object.defineProperty(event, "source", { value: source });
  await act(async () => {
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

// The callback's text sits under this label, apart from the app's sentence.
const SIGN_IN_SERVER = /^Message from the connector's sign-in server:$/;
const DID_NOT_COMPLETE = "Sign-in did not complete.";

// Finds `text` under the sign-in server's label, in the same alert as the
// app's own sentence but outside the labelled box that holds the text.
const findServerMessage = async (text) => {
  const box = await screen.findByRole("group", { name: SIGN_IN_SERVER });
  expect(within(box).getByText(text)).toBeInTheDocument();
  expect(within(box).queryByText(DID_NOT_COMPLETE)).not.toBeInTheDocument();
  const alert = box.closest('[role="alert"]');
  expect(alert).not.toBeNull();
  expect(within(alert).getByText(DID_NOT_COMPLETE)).toBeInTheDocument();
  return box;
};

const authenticateCalls = () =>
  mocks.post.mock.calls.filter(([url]) => url === AUTHENTICATE_URL);

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ConnectorSettingsPage />
    </QueryClientProvider>,
  );

describe("Connector settings — sign-in popup", () => {
  let openSpy;

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({ data: { results: [LIST_ROW] } });
      }
      if (url === "/falcon-ai/mcp-connectors/conn-oauth/") {
        return Promise.resolve({ data: { result: DETAIL } });
      }
      return Promise.resolve({ data: {} });
    });
    mocks.post.mockImplementation((url) =>
      Promise.resolve({
        data: url === AUTHENTICATE_URL ? { authorization_url: AUTH_URL } : {},
      }),
    );
    openSpy = vi.spyOn(window, "open").mockReturnValue(null);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it("shows the omitted tool and reason on a connected connector", async () => {
    const warning = "Skipped orders_export: definition exceeds 16,384 bytes.";
    mocks.get.mockImplementation((url) =>
      Promise.resolve({
        data: url.endsWith("/conn-oauth/")
          ? {
              result: {
                ...DETAIL,
                is_verified: true,
                discovery_warning: warning,
              },
            }
          : { results: [LIST_ROW] },
      }),
    );
    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    expect(await screen.findByText(warning)).toBeInTheDocument();
  });

  it("shows a notice and Continue sign-in when Re-authenticate is blocked", async () => {
    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );

    expect(
      await screen.findByText(/browser blocked the sign-in window/i),
    ).toBeInTheDocument();
    expect(openSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /continue sign-in/i }));

    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(openSpy).toHaveBeenLastCalledWith(
      AUTH_URL,
      POPUP_NAME,
      "width=600,height=700,popup=yes",
    );
    // Another authenticate call would rotate the OAuth state.
    expect(authenticateCalls()).toHaveLength(1);
  });

  it("offers a fresh sign-in when the popup closes without reporting back", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    expect(
      screen.queryByRole("button", { name: /sign in again/i }),
    ).not.toBeInTheDocument();

    // The connector is read again first; a failed exchange is stored on it.
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({ data: { results: [LIST_ROW] } });
      }
      if (url === "/falcon-ai/mcp-connectors/conn-oauth/") {
        return Promise.resolve({
          data: { result: { ...DETAIL, last_error: "invalid_grant" } },
        });
      }
      return Promise.resolve({ data: {} });
    });
    popup.closed = true;

    expect(
      await screen.findByText(
        /sign-in did not report back/i,
        {},
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/blocked/i)).not.toBeInTheDocument();
    expect(await screen.findByText("invalid_grant")).toBeInTheDocument();

    // The first url may have been used, so a new one is asked for.
    const freshUrl = "https://auth.example.test/authorize?x=2";
    mocks.post.mockImplementation((url) =>
      Promise.resolve({
        data: url === AUTHENTICATE_URL ? { authorization_url: freshUrl } : {},
      }),
    );
    openSpy.mockReturnValue({ closed: false });
    fireEvent.click(screen.getByRole("button", { name: /sign in again/i }));

    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(2));
    expect(openSpy).toHaveBeenLastCalledWith(
      freshUrl,
      POPUP_NAME,
      "width=600,height=700,popup=yes",
    );
    expect(authenticateCalls()).toHaveLength(2);
    await waitFor(() =>
      expect(
        screen.queryByText(/sign-in did not report back/i),
      ).not.toBeInTheDocument(),
    );
  });

  it("treats a popup that signed in but never reported back as signed in", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // The callback page signed the connector in, but a
    // Cross-Origin-Opener-Policy cut window.opener: no message arrives and
    // the popup reads as closed here.
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({
          data: { results: [{ ...LIST_ROW, is_verified: true }] },
        });
      }
      if (url === "/falcon-ai/mcp-connectors/conn-oauth/") {
        return Promise.resolve({
          data: { result: { ...DETAIL, is_verified: true, last_error: "" } },
        });
      }
      return Promise.resolve({ data: {} });
    });
    popup.closed = true;

    // The success path runs: tool discovery for that connector.
    await waitFor(
      () =>
        expect(
          mocks.post.mock.calls.filter(([url]) => url.includes("discover")),
        ).toHaveLength(1),
      { timeout: 3000 },
    );
    expect(
      screen.queryByText(/sign-in did not report back/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /sign in again/i }),
    ).not.toBeInTheDocument();
  });

  it("shows a failed token exchange once, from the reloaded last_error", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // As the backend sends them: it stores the bare reason as last_error and
    // the callback page posts it with a prefix.
    const stored = "invalid_grant";
    const posted = `Token exchange failed: ${stored}`;
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({ data: { results: [LIST_ROW] } });
      }
      if (url === "/falcon-ai/mcp-connectors/conn-oauth/") {
        return Promise.resolve({
          data: { result: { ...DETAIL, last_error: stored } },
        });
      }
      return Promise.resolve({ data: {} });
    });

    await postCallback(popup, { status: "error", message: posted });

    // The reload lands with the stored reason...
    expect(await screen.findByText(stored)).toBeInTheDocument();
    // ...and the callback's copy of it is not listed as a second error.
    expect(screen.queryByText(posted)).not.toBeInTheDocument();
    expect(screen.getAllByText(/invalid_grant/)).toHaveLength(1);
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
  });

  it("shows an error callback on the connector that opened the popup and reloads it", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const listUrl = "/falcon-ai/mcp-connectors/";
    const detailUrl = "/falcon-ai/mcp-connectors/conn-oauth/";
    const loads = (url) =>
      mocks.get.mock.calls.filter(([called]) => called === url).length;
    const listLoads = loads(listUrl);
    const detailLoads = loads(detailUrl);

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });

    await findServerMessage("Consent was denied.");
    await waitFor(() => expect(loads(listUrl)).toBeGreaterThan(listLoads));
    await waitFor(() => expect(loads(detailUrl)).toBeGreaterThan(detailLoads));
    // No tool discovery: nothing was authorised.
    expect(
      mocks.post.mock.calls.filter(([url]) => url.includes("discover")),
    ).toHaveLength(0);
  });

  it("runs discovery and a reload for the popup's success, not for a forged one", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const detailUrl = "/falcon-ai/mcp-connectors/conn-oauth/";
    const discoverCalls = () =>
      mocks.post.mock.calls.filter(([url]) => url.includes("discover"));
    const detailLoads = () =>
      mocks.get.mock.calls.filter(([url]) => url === detailUrl).length;
    const before = detailLoads();

    await postCallback(window, { status: "success" });
    await postCallback({ closed: false }, { status: "success" });
    expect(discoverCalls()).toHaveLength(0);
    expect(detailLoads()).toBe(before);

    await postCallback(popup, { status: "success" });
    await waitFor(() => expect(discoverCalls()).toHaveLength(1));
    await waitFor(() => expect(detailLoads()).toBeGreaterThan(before));
  });

  it("ignores a callback that did not come from the popup it opened", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const forged = {
      status: "error",
      message: "Sign-in failed: go to https://evil.example.test",
    };
    await postCallback(window, forged);
    await postCallback({ closed: false }, forged);
    // The popup itself, but on a page that is not the API's callback page.
    await postCallback(popup, forged, "https://auth.attacker.test");

    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });
    await findServerMessage("Consent was denied.");
  });

  it("shows the sign-in server's text as plain text under its own label", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // Markup and an address arrive as the server wrote them.
    const remote =
      '<a href="https://evil.example.test">Reset your password</a> at https://evil.example.test';
    await postCallback(popup, { status: "error", message: remote });

    const box = await findServerMessage(remote);
    const alert = box.closest('[role="alert"]');
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
    expect(
      within(alert).queryByText("Reset your password"),
    ).not.toBeInTheDocument();
  });

  it("shows no text from an error that arrives after the popup's success", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const listUrl = "/falcon-ai/mcp-connectors/";
    const detailUrl = "/falcon-ai/mcp-connectors/conn-oauth/";
    const loads = (url) =>
      mocks.get.mock.calls.filter(([called]) => called === url).length;
    const detailLoads = loads(detailUrl);

    await postCallback(popup, { status: "success" });
    await waitFor(() =>
      expect(
        mocks.post.mock.calls.filter(([url]) => url.includes("discover")),
      ).toHaveLength(1),
    );
    await waitFor(() => expect(loads(detailUrl)).toBeGreaterThan(detailLoads));
    const listLoads = loads(listUrl);

    await postCallback(popup, {
      status: "error",
      message: "Sign in again at https://evil.example.test",
    });

    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(DID_NOT_COMPLETE)).not.toBeInTheDocument();
    // Not believed at all: nothing was reloaded for it.
    expect(loads(listUrl)).toBe(listLoads);
  });

  it("shows no text from an error that arrives after sign-in was said not to report back", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    popup.closed = true;
    await screen.findByText(
      /sign-in did not report back/i,
      {},
      { timeout: 3000 },
    );

    await postCallback(popup, {
      status: "error",
      message: "Sign in again at https://evil.example.test",
    });

    // The late error still settles the attempt, in the app's own words...
    expect(await screen.findByText(DID_NOT_COMPLETE)).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByText(/sign-in did not report back/i),
      ).not.toBeInTheDocument(),
    );
    // ...and its text is not shown.
    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
  });
});
