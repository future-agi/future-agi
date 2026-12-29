import React, { StrictMode } from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";

vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "https://api.example.test",
}));

import UnlockAccountView from "../unlock-account-view";

const PAGE = "/auth/jwt/unlock-account";
const TOKEN = "synthetic-unlock-token";
const REDEEM_URL = "https://api.example.test/accounts/signin-unlock/redeem/";

const answer = (status) => ({ ok: status >= 200 && status < 300, status });

let fetchMock;

function openLink(search = `?token=${TOKEN}`, { strict = false } = {}) {
  window.history.replaceState(null, "", `${PAGE}${search}`);
  const tree = (
    <Routes>
      <Route path={PAGE} element={<UnlockAccountView />} />
      <Route path={paths.auth.jwt.login} element={<div>Log in page</div>} />
    </Routes>
  );
  return render(strict ? <StrictMode>{tree}</StrictMode> : tree);
}

const unlockButton = () =>
  screen.getByRole("button", { name: "Unlock sign-in" });

describe("UnlockAccountView", () => {
  beforeEach(() => {
    fetchMock = vi.fn(() => Promise.resolve(answer(200)));
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it("sends nothing on opening and takes only the token out of the address", async () => {
    openLink(`?token=${TOKEN}&lang=en`, { strict: true });

    await waitFor(() => expect(window.location.search).toBe("?lang=en"));
    expect(window.location.pathname).toBe(PAGE);
    expect(unlockButton()).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("posts the token once on the reader's click, then leads to log in", async () => {
    openLink();

    const button = unlockButton();
    fireEvent.click(button);
    fireEvent.click(button);

    expect(await screen.findByText("Sign-in unlocked")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(REDEEM_URL);
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("omit");
    expect(JSON.parse(init.body)).toEqual({ token: TOKEN });

    fireEvent.click(screen.getByRole("button", { name: "Continue to log in" }));
    expect(await screen.findByText("Log in page")).toBeInTheDocument();
  });

  it("offers log in and a password reset when the link is refused", async () => {
    fetchMock.mockResolvedValue(answer(400));
    openLink();

    fireEvent.click(unlockButton());

    expect(
      await screen.findByText("Unlock link unavailable"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Go to log in" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Reset password" }),
    ).toHaveAttribute("href", paths.auth.jwt["forget-password"]);
  });

  it.each([
    [
      "the API is busy",
      () => Promise.resolve(answer(429)),
      "Too many attempts. Please wait a while and try again.",
    ],
    [
      "the API is unavailable",
      () => Promise.resolve(answer(503)),
      "Could not unlock sign-in. Please try again.",
    ],
    [
      "the network fails",
      () => Promise.reject(new TypeError("Failed to fetch")),
      "Could not unlock sign-in. Please try again.",
    ],
  ])("keeps the link for another try when %s", async (_label, first, text) => {
    fetchMock.mockImplementationOnce(first);
    openLink();

    fireEvent.click(unlockButton());
    expect(await screen.findByText(text)).toBeInTheDocument();

    fireEvent.click(unlockButton());
    expect(await screen.findByText("Sign-in unlocked")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      token: TOKEN,
    });
  });

  it.each(["", "?token=", "?token=%20"])(
    "shows the link as unavailable for the address query '%s'",
    (search) => {
      openLink(search);

      expect(screen.getByText("Unlock link unavailable")).toBeInTheDocument();
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );
});
