import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { QueryClient } from "@tanstack/react-query";

import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared/signInProbe";

import { ShellTestProviders } from "./test-providers";
import { rolloutQueryClient } from "./rollout-fixtures";
import { resetGatewayProbe, settleGatewayProbe } from "../gatewayProbe";
import OmegaNotEnabledPage, {
  OMEGA_NO_ANSWER_AFTER_MS,
  OMEGA_NO_ANSWER_LINE,
  OMEGA_NO_ANSWER_TITLE,
} from "../OmegaNotEnabledPage";

// The admin steps show to workspace owners and admins only (roles test).
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    authenticated: true,
    user: { organization_role: "Owner" },
  }),
}));

const SETUP_DOCS = "https://docs.futureagi.com/docs/self-hosting";

function renderPage(props) {
  return render(
    <ShellTestProviders>
      <OmegaNotEnabledPage {...props} />
    </ShellTestProviders>,
  );
}

describe("console off page", () => {
  it("has a page header with the sidebar's name for it and one line on what it does", () => {
    renderPage();
    // The heading is the label the sidebar keeps lit on these pages.
    expect(
      screen.getByRole("heading", { level: 1, name: "Sandboxes" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Run AI agents and give them isolated sandboxes for running code.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Agents and sandboxes aren't turned on",
      }),
    ).toBeInTheDocument();
  });

  it("says who can turn it on once", () => {
    const { container } = renderPage();
    const mentions = container.textContent.match(/administrator/gi) ?? [];
    expect(mentions).toHaveLength(1);
    expect(container.textContent).toContain(
      "An administrator can turn them on for this deployment.",
    );
    expect(container.textContent).not.toContain("Ask an administrator");
    expect(container.textContent).not.toContain("Only an administrator");
  });

  it("shows no console glyph", () => {
    const { container } = renderPage();
    expect(container.querySelector('[data-omega-icon="console"]')).toBeNull();
  });

  it("keeps the status title at the size of every other empty-state title", () => {
    renderPage();
    const status = screen.getByRole("heading", { level: 2 });
    expect(getComputedStyle(status).fontSize).not.toBe("1.25rem");
  });

  it("balances the status title lines so no word is left alone on a line", () => {
    renderPage();
    const status = screen.getByRole("heading", { level: 2 });
    expect(status).toHaveStyle({ textWrap: "balance" });
  });

  it("offers the setup guide and a link to copy for the admin", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const before = window.location.href;
    window.history.pushState({}, "", "/dashboard/agents?invite=abc#token");
    renderPage();
    const guide = screen.getByRole("link", { name: /Read setup guide/ });
    expect(guide).toHaveAttribute("href", SETUP_DOCS);
    expect(guide).toHaveAttribute("target", "_blank");
    const copy = screen.getByRole("button", {
      name: "Copy link for your admin",
    });
    fireEvent.click(copy);
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    // Origin and path only: the query and hash are left out.
    expect(writeText.mock.calls[0][0]).toBe(
      `${window.location.origin}/dashboard/agents`,
    );
    window.history.pushState({}, "", before);
    // The button itself says Link copied, then goes back to its label.
    await waitFor(() => expect(copy).toHaveTextContent("Link copied"));
    expect(screen.queryByText("Copy a request for your admin")).toBeNull();
  });

  it("returns the copy button to its label after a moment", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      Object.assign(navigator, {
        clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
      });
      renderPage();
      const button = screen.getByRole("button", {
        name: "Copy link for your admin",
      });
      fireEvent.click(button);
      await waitFor(() => expect(button).toHaveTextContent("Link copied"));
      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      expect(button).toHaveTextContent("Copy link for your admin");
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the switch and the restart inside a collapsed For admins section", () => {
    const { container } = renderPage({ standalone: true });
    expect(container.textContent).not.toMatch(/VITE_|omega|gateway|restart/i);
    const toggle = screen.getByRole("button", { name: "For admins" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("feature-off-admin-details")).toBeNull();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const details = screen.getByTestId("feature-off-admin-details");
    expect(toggle).toHaveAttribute("aria-controls", details.id);
    expect(within(details).getByText("VITE_OMEGA_CONSOLE=1")).toBeVisible();
    expect(within(details).getByText("omega.enabled: true")).toBeVisible();
    expect(details).toHaveTextContent(/restart the frontend/i);
  });

  it("tells admins the automatic path needs neither a reload nor a restart", () => {
    renderPage({ standalone: true });
    fireEvent.click(screen.getByRole("button", { name: "For admins" }));
    const details = screen.getByTestId("feature-off-admin-details");
    const [, automatic, explicit] = details.querySelectorAll("p");
    expect(automatic).toHaveTextContent(
      "Left empty, the frontend turns them on by itself when the agent gateway answers its health check. While this page is open it asks again every 30 seconds, and opens when the gateway answers. No restart is needed.",
    );
    expect(explicit).toHaveTextContent(
      "To turn them on without asking, set VITE_OMEGA_CONSOLE=1 in the frontend's runtime config. Then restart the frontend.",
    );
  });

  // Walk gdfa52b step 6: on a self-hosted install the switch alone led admin
  // and member to "Page not found". The steps name what the switch needs: the
  // gateway first (with a guide that exists), then the organization's
  // admission, which the Sandboxes page names when it is missing.
  it("tells admins every step the switch needs: the gateway, then the organization's admission", () => {
    renderPage({ standalone: true });
    fireEvent.click(screen.getByRole("button", { name: "For admins" }));
    const details = screen.getByTestId("feature-off-admin-details");
    const [gateway, , , admission] = details.querySelectorAll("p");
    expect(gateway).toHaveTextContent(
      "Agents and sandboxes need the Sandboxes gateway on this site at /omega/api. With Helm, set omega.enabled: true. Docker Compose doesn't start it: start it and route /omega/api to it as the gateway setup guide shows.",
    );
    expect(
      within(gateway).getByRole("link", { name: "gateway setup guide" }),
    ).toHaveAttribute(
      "href",
      "https://github.com/future-agi/future-agi/blob/main/INSTALLATION.md#sandboxes-on-omega-ee-optional",
    );
    expect(admission).toHaveTextContent(
      'Then admit your organization to each product. In the API container, staff holding omega_rollout.operate_rollout runs python manage.py omega_rollout allow sandboxes --org <organization id> --cohort staff --actor <their email> --reason "...". Until then, Sandboxes says the organization isn\'t admitted.',
    );
  });
});

describe("the same page while the gateway does not answer", () => {
  afterEach(() => {
    vi.useRealTimers();
    resetGatewayProbe();
    vi.unstubAllGlobals();
  });

  it("says so with Try again, and nothing about turning it on", async () => {
    vi.useFakeTimers();
    let settle;
    let normalCalls = 0;
    const fetchMock = vi.fn((_url, init) => {
      if (init?.redirect === "manual") {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      normalCalls += 1;
      if (normalCalls === 1) {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return new Promise((_resolve, reject) => {
        settle = () => reject(new TypeError("Failed to fetch"));
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    await settleGatewayProbe();
    const { container } = render(
      <ShellTestProviders>
        <MemoryRouter>
          <OmegaNotEnabledPage />
        </MemoryRouter>
      </ShellTestProviders>,
    );
    expect(screen.queryByText(OMEGA_NO_ANSWER_TITLE)).not.toBeInTheDocument();
    // The question asked again after one second is lost as well.
    await act(() => vi.advanceTimersByTimeAsync(1000));
    settle();
    await act(() =>
      vi.advanceTimersByTimeAsync(OMEGA_NO_ANSWER_AFTER_MS - 2500),
    );
    expect(screen.queryByText(OMEGA_NO_ANSWER_TITLE)).not.toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(1500));
    expect(screen.getByText(OMEGA_NO_ANSWER_TITLE)).toBeInTheDocument();
    expect(screen.getByText(OMEGA_NO_ANSWER_LINE)).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/turned on|administrator/i);

    settle();
    await act(() => vi.advanceTimersByTimeAsync(0));
    const asked = normalCalls;
    const button = screen.getByRole("button", { name: "Try again" });
    fireEvent.click(button);
    expect(normalCalls).toBe(asked + 1);
    expect(button).toBeDisabled();
    settle();
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(button).toBeEnabled();
  });

  it("shows the expired sign-in words and Reload page immediately on hosted and self-hosted without 404", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url, init) => {
        if (init?.redirect === "manual") {
          return { type: "opaqueredirect", status: 0, ok: false };
        }
        throw new TypeError("Failed to fetch");
      }),
    );
    await settleGatewayProbe();
    render(
      <ShellTestProviders
        queryClient={rolloutQueryClient({ admitted: [], displayMode: "cloud" })}
      >
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <OmegaNotEnabledPage product="console" />
        </MemoryRouter>
      </ShellTestProviders>,
    );
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeInTheDocument();
  });
});

// On hosted nobody who reads the page can turn anything on: no word for an
// operator may show there, for an admin neither.
describe("the same page on hosted", () => {
  const OPERATOR_WORDS =
    /administrator|deployment|VITE_|Helm|omega_rollout|restart|setup guide|For admins/i;

  function Url() {
    return <p data-testid="url">{useLocation().pathname}</p>;
  }

  function renderHosted(product, queryClient) {
    return render(
      <ShellTestProviders
        queryClient={
          queryClient ??
          rolloutQueryClient({ admitted: [], displayMode: "cloud" })
        }
      >
        <MemoryRouter initialEntries={["/dashboard/somewhere"]}>
          <OmegaNotEnabledPage product={product} />
          <Url />
        </MemoryRouter>
      </ShellTestProviders>,
    );
  }

  it.each([
    ["console", "Omega Console", "Omega Console isn't enabled"],
    ["sandboxes", "Sandboxes", "Sandboxes aren't enabled"],
  ])("offers to request access to %s", (product, title, status) => {
    const { container } = renderHosted(product);
    expect(
      screen.getByRole("heading", { level: 1, name: title }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: `${status} for this workspace yet`,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Request access/ }),
    ).toHaveAttribute(
      "href",
      expect.stringMatching(/^https:\/\/futureagi\.com\/talk-to-human\//),
    );
    expect(container.textContent).not.toMatch(OPERATOR_WORDS);
  });

  it.each(["deployments", "hub", "studio_tab", undefined])(
    "sends %s to the standard 404",
    (product) => {
      const { container } = renderHosted(product);
      expect(screen.getByTestId("url")).toHaveTextContent("/404");
      expect(container.textContent).not.toMatch(OPERATOR_WORDS);
    },
  );

  it("shows no operator's step while the server has not said what it is", () => {
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false, queryFn: () => new Promise(() => {}) },
      },
    });
    const { container } = renderHosted("console", client);
    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(container.textContent).not.toMatch(OPERATOR_WORDS);
  });
});
