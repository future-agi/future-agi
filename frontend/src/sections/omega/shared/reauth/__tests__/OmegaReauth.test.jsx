// Omega wants a recent check that it's this person (401
// omega_reauthentication_required) while a page of the tabs is open. The page's
// owner, the strip, the key minter, the Omega client, the step-up and the host's
// axios instance are the real ones; only the network is played.
import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
  useMutation,
  useQuery,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";

import OmegaReauth from "../OmegaReauth";
import ReauthNotice from "../ReauthNotice";
import { REAUTH_COPY, REAUTH_PROMPT } from "../reauthCopy";
import { useReauthNote } from "../useReauthNote";
import {
  EXCHANGE,
  STATUS,
  STEPPED_UP,
  SignedIn,
  TOO_OLD,
  heldBack,
  logout,
  methods,
  realGateway,
  refusal,
  startServer,
  typePassword,
} from "./server";

const ROUTE = "/dashboard/deployments/dep-1?tab=logs#latest";
const NEEDS =
  "Future AGI needs a recent check that it's you before it can go on.";

let location;
function LocationProbe() {
  location = useLocation();
  return null;
}

const otherRead = vi.fn(async () => "other");
/** A page with one list, one form and one list that is not Omega's. */
function Page({ gateway }) {
  const [name, setName] = useState("");
  const list = useQuery({
    queryKey: ["omega-deployments", "ws", "list"],
    queryFn: () => gateway.omegaJson("/workspace/deployments"),
  });
  useQuery({ queryKey: ["projects"], queryFn: otherRead });
  const save = useMutation({
    mutationFn: (json) =>
      gateway.omegaJson("/workspace/deployments", { method: "POST", json }),
  });
  const note = useReauthNote(save.error, "Press Save to save it.");
  return (
    <>
      <ReauthNotice />
      <p data-testid="rows">{list.data?.rows}</p>
      <input
        aria-label="Name"
        value={name}
        onChange={(event) => setName(event.target.value)}
      />
      <button type="button" onClick={() => list.refetch()}>
        Refresh
      </button>
      <button type="button" onClick={() => save.mutate({ name })}>
        Save
      </button>
      <div data-testid="save-error">
        {note?.text}
        {note?.action}
      </div>
      <div data-testid="saved">{save.data ? "saved" : ""}</div>
    </>
  );
}
Page.propTypes = { gateway: PropTypes.object.isRequired };

let server;
let gateway;
const open = async () => {
  let reads = 0;
  gateway = realGateway((_, init) => {
    if (init?.method === "POST") return [200, { id: "dep-2" }];
    reads += 1;
    return [200, { rows: `read ${reads}` }];
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={createTheme()}>
        <SignedIn>
          <MemoryRouter initialEntries={[ROUTE]}>
            <LocationProbe />
            <OmegaReauth>
              <Page gateway={gateway} />
            </OmegaReauth>
          </MemoryRouter>
        </SignedIn>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(rows()).toHaveTextContent("read 1"));
  return view;
};

const rows = () => screen.getByTestId("rows");
const saveError = () => screen.getByTestId("save-error");
const strip = () => screen.queryByTestId("omega-reauth-notice");
const dialog = () => screen.queryByRole("dialog");
// `hidden`: a dialog that is open hides the page from assistive technology.
const press = (name) =>
  act(async () =>
    fireEvent.click(screen.getByRole("button", { name, hidden: true })),
  );
const type = (value) =>
  fireEvent.change(screen.getByLabelText("Name"), { target: { value } });
const closed = () => waitFor(() => expect(dialog()).toBeNull());
const flush = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });

// The host loads its API contract with the first request; it is large.
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  server = startServer();
  logout.mockClear();
  otherRead.mockClear();
});
afterEach(() => {
  server.stop();
  focusManager.setFocused(undefined);
  vi.restoreAllMocks();
});

describe("a page that was open when the sign-in check got too old", () => {
  it("says so above the page after a read, without a dialog, and keeps the rows", async () => {
    await open();
    expect(strip()).toBeNull();
    server.fresh = false;
    await press("Refresh");
    await waitFor(() => expect(strip()).toBeInTheDocument());
    await press("Refresh");
    await flush();

    expect(strip()).toHaveTextContent(REAUTH_COPY.prompt.notice);
    expect(dialog()).toBeNull();
    expect(rows()).toHaveTextContent("read 1");
    expect(server.callsTo(STATUS)).toHaveLength(1);
    expect(document.body).not.toHaveTextContent(
      /session has ended|signed out/i,
    );
  });

  it("confirms in place: the strip goes, Omega's data is read again and nothing else", async () => {
    await open();
    server.fresh = false;
    await press("Refresh");
    await waitFor(() => expect(strip()).toBeInTheDocument());
    await press("Confirm it's you");
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      REAUTH_PROMPT.title,
    );
    await typePassword();

    await closed();
    expect(strip()).toBeNull();
    await waitFor(() => expect(rows()).toHaveTextContent("read 2"));
    expect(otherRead).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/dashboard/deployments/dep-1");
    expect(logout).not.toHaveBeenCalled();
  });

  it("says what went wrong after a wrong password and lets the person try again", async () => {
    await open();
    server.fresh = false;
    const accept = server.stepUp;
    server.stepUp = () => refusal(400, "step_up_invalid");
    await press("Save");
    await typePassword("wrong");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      REAUTH_PROMPT.failed,
    );
    server.stepUp = accept;
    await typePassword();
    await closed();
    expect(strip()).toBeNull();
  });
});

describe("a change that was refused", () => {
  it("asks at once, once, and is never sent by itself", async () => {
    await open();
    type("greeter");
    server.fresh = false;
    await press("Save");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Cancel" })),
    );
    await closed();
    expect(saveError()).toHaveTextContent(NEEDS);

    // It interrupts once. After Cancel only the buttons ask.
    await press("Save");
    await flush();
    expect(dialog()).toBeNull();
    fireEvent.click(screen.getByTestId("omega-reauth-note-action"));
    await typePassword();
    await closed();

    await waitFor(() =>
      expect(saveError()).toHaveTextContent(
        "Confirmed. Press Save to save it.",
      ),
    );
    await waitFor(() => expect(rows()).toHaveTextContent("read 2"));
    expect(gateway.writes()).toHaveLength(0);
    expect(screen.getByLabelText("Name")).toHaveValue("greeter");

    await press("Save");
    await waitFor(() =>
      expect(screen.getByTestId("saved")).toHaveTextContent("saved"),
    );
    expect(gateway.writes().map(({ body }) => body)).toEqual([
      { name: "greeter" },
    ]);
  });

  it("opens one dialog for two changes that are refused before the methods are known", async () => {
    await open();
    server.fresh = false;
    const status = heldBack();
    server.status = status.promise;
    await press("Save");
    await press("Save");
    await flush();
    expect(dialog()).toBeNull();
    await status.release(methods({ password: true }));
    await waitFor(() => expect(screen.getAllByRole("dialog")).toHaveLength(1));
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Cancel" })),
    );
    await closed();
    await flush();
    expect(dialog()).toBeNull();
    expect(server.callsTo(STATUS)).toHaveLength(1);
  });

  it("asks again when the check gets too old a second time", async () => {
    await open();
    server.fresh = false;
    await press("Save");
    await typePassword();
    await closed();
    server.fresh = false;
    await press("Save");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("never says 'Confirmed.' for a refusal that came late", async () => {
    await open();
    const late = heldBack();
    const answer = server.exchange;
    server.exchange = () => late.promise;
    await press("Save");
    server.exchange = answer;
    await press("Refresh");
    await waitFor(() => expect(rows()).toHaveTextContent("read 2"));
    await late.release(TOO_OLD);

    await waitFor(() => expect(saveError()).toHaveTextContent(NEEDS));
    expect(saveError()).toHaveTextContent("Press Save to save it.");
    expect(saveError()).not.toHaveTextContent("Confirmed");
    expect(strip()).toBeNull();
    expect(dialog()).toBeNull();
  });
});

describe("while the person types the password", () => {
  it("another read, also by coming back to the window, leaves the dialog and the text", async () => {
    await open();
    server.fresh = false;
    await press("Save");
    fireEvent.change(await screen.findByLabelText("Password"), {
      target: { value: "half" },
    });
    await act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await flush();
    expect(screen.getByLabelText("Password")).toHaveValue("half");
  });

  it("a poll that is accepted meanwhile still refreshes the page, once it is over", async () => {
    await open();
    server.fresh = false;
    await press("Save");
    const step = heldBack();
    server.stepUp = () => step.promise;
    await typePassword();
    // Confirmed in another tab: this poll gets a key before the step-up ends.
    server.fresh = true;
    await press("Refresh");
    await waitFor(() => expect(strip()).toBeNull());
    await step.release(STEPPED_UP);
    await closed();
    await waitFor(() => expect(rows()).not.toHaveTextContent("read 1"));
    await waitFor(() =>
      expect(saveError()).toHaveTextContent("Confirmed. Press Save"),
    );
    expect(gateway.writes()).toHaveLength(0);
  });
});

describe("a session that cannot confirm here", () => {
  const WAYS = [
    ["add-method", methods({}), ["Sign in again", "Open profile settings"]],
    ["social", methods({}, "google"), ["Sign in again with Google"]],
    [
      "organization",
      refusal(403, "saml_scoped_session"),
      ["Sign in another way"],
    ],
    ["support", refusal(403, "support_session"), ["Sign in as yourself"]],
  ];
  it.each(WAYS)("%s: says what to do instead", async (way, status, buttons) => {
    await open();
    server.fresh = false;
    server.status = status;
    await press("Save");
    const info = await screen.findByTestId("omega-reauth-info");
    expect(info).toHaveTextContent(REAUTH_COPY[way].title);
    expect(info).toHaveTextContent(REAUTH_COPY[way].notice);
    for (const name of buttons)
      expect(within(info).getByRole("button", { name })).toBeInTheDocument();
    expect(screen.queryByLabelText("Password")).toBeNull();

    fireEvent.click(within(info).getByRole("button", { name: "Cancel" }));
    await closed();
    expect(strip()).toHaveTextContent(REAUTH_COPY[way].notice);
  });

  it("shows on every button that the provider is opening", async () => {
    await open();
    server.fresh = false;
    server.status = methods({}, "google");
    await press("Save");
    const info = await screen.findByTestId("omega-reauth-info");
    const address = heldBack();
    server.providerLogin = address.promise;
    fireEvent.click(
      within(info).getByRole("button", { name: "Sign in again with Google" }),
    );
    await waitFor(() =>
      expect(
        within(info).getByRole("button", { name: "Opening Google…" }),
      ).toBeDisabled(),
    );
    expect(screen.getByTestId("omega-reauth-action")).toBeDisabled();
    // Closing it would not stop the sign-in either.
    const cancel = within(info).getByRole("button", { name: "Cancel" });
    expect(cancel).toBeDisabled();
    expect(within(info).queryByRole("button", { name: "Close" })).toBeNull();
    fireEvent.click(cancel);
    fireEvent.keyDown(within(info).getByRole("dialog"), { key: "Escape" });
    expect(screen.getByTestId("omega-reauth-info")).toBeInTheDocument();
    await address.release({ status: 503, data: {} });
    await waitFor(() => expect(location.pathname).toBe("/auth/jwt/login"));
  });

  it("puts the prompt in place of what it said when a social session confirms another way", async () => {
    await open();
    server.fresh = false;
    server.status = methods({ password: true }, "github");
    await press("Save");
    const info = await screen.findByTestId("omega-reauth-info");
    expect(
      within(info).getByRole("button", { name: "Sign in again with GitHub" }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(info).getByRole("button", { name: "Confirm another way" }),
    );
    await typePassword();
    await closed();
    expect(strip()).toBeNull();
    expect(logout).not.toHaveBeenCalled();
  });

  it("signs out before the sign-in page opens, which leads back to the same place", async () => {
    await open();
    server.fresh = false;
    server.status = methods({});
    await press("Refresh");
    await screen.findByRole("button", { name: "Sign in again" });
    await press("Sign in again");
    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
  });

  it("is told so also when the check passed and Omega refuses all the same", async () => {
    await open();
    server.fresh = false;
    server.stepUp = () => STEPPED_UP;
    await press("Refresh");
    await waitFor(() => expect(strip()).toBeInTheDocument());
    await press("Confirm it's you");
    await typePassword();
    await closed();
    expect(strip()).toHaveTextContent(REAUTH_COPY.organization.notice);
  });
});

it("another tab that confirmed is noticed on the way back to this one", async () => {
  await open();
  server.fresh = false;
  await press("Refresh");
  await waitFor(() => expect(strip()).toBeInTheDocument());
  server.fresh = true;
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await waitFor(() => expect(strip()).toBeNull());
  await waitFor(() => expect(rows()).not.toHaveTextContent("read 1"));
});

it("another failure of the exchange is no wish for a confirmation", async () => {
  await open();
  server.exchange = () => refusal(503, "service_unavailable");
  const asked = server.callsTo(EXCHANGE).length;
  await press("Refresh");
  await flush();
  expect(server.callsTo(EXCHANGE)).toHaveLength(asked + 1);
  expect(strip()).toBeNull();
  expect(server.callsTo(STATUS)).toHaveLength(0);
});

it("no words speak of the Console: they stand on other pages", () => {
  expect(JSON.stringify({ REAUTH_COPY, REAUTH_PROMPT })).not.toMatch(
    /console|omega/i,
  );
});
