import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: the path goes through the real apiPath.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { MemoryRouter, Route, Routes } from "react-router-dom";
import axios from "src/utils/axios";
import { closeSnackbar, enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { Events, trackEvent } from "src/utils/Mixpanel";
import SaveExplanationButton, {
  SAVED_TIP,
  SAVE_TIP,
  VIEWER_CANT_SAVE,
} from "../SaveExplanationButton";
import { whyKeys } from "../whyApi";
import { whyListKeys } from "../whyList";
import { explanation } from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const SAVED_PATH = "/tracer/why/explanations/e1/saved/";
const SAVED_AT = "2026-12-02T09:00:00+00:00";

function renderButton({ saved = null, role = "Member", onChanged } = {}) {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const changed = onChanged ?? vi.fn();
  const { unmount } = render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <MemoryRouter initialEntries={["/dashboard/insights/p1/why"]}>
            <Routes>
              <Route
                path="/dashboard/insights/p1/why"
                element={
                  <SaveExplanationButton
                    explanation={explanation({ saved_at: saved })}
                    projectId="p1"
                    onChanged={changed}
                  />
                }
              />
              <Route
                path="/dashboard/insights/p1/reports/why"
                element={<div>changes page</div>}
              />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { invalidate, onChanged: changed, unmount };
}

const button = () => screen.getByTestId("why-save");

beforeEach(() => {
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.delete).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(trackEvent).mockClear();
});

describe("Save", () => {
  it("keeps the explanation in What changed this week, then reads Saved", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e1", saved_at: SAVED_AT } },
    });
    const { invalidate, onChanged } = renderButton();
    expect(button()).toHaveTextContent(/^Save$/);
    expect(button()).toHaveAttribute("aria-pressed", "false");
    expect(button()).toHaveClass("MuiButton-outlined");
    fireEvent.mouseOver(button());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(SAVE_TIP);

    fireEvent.click(button());
    await waitFor(() => expect(button()).toHaveTextContent(/^Saved$/));
    expect(axios.post).toHaveBeenCalledWith(SAVED_PATH);
    expect(button()).toHaveAttribute("aria-pressed", "true");
    // Where it went, and when its numbers are from.
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Saved to What changed this week. Numbers as of Dec 2, 00:00 UTC.",
      { variant: "success", action: expect.any(Function) },
    );
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: whyListKeys.list("p1"),
    });
    expect(
      vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyActionClicked),
    ).toEqual([
      [
        Events.whyActionClicked,
        {
          project_id: "p1",
          explanation_id: "e1",
          action: "save",
          verdict_kind: "cause",
        },
      ],
    ]);
  });

  it("offers Open in the saved toast, which goes to What changed this week", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e1", saved_at: SAVED_AT } },
    });
    renderButton();
    fireEvent.click(button());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    const [, options] = vi.mocked(enqueueSnackbar).mock.calls[0];
    // The toast's own button, rendered as notistack renders it.
    render(<MemoryRouter>{options.action("toast-1")}</MemoryRouter>);
    const open = screen.getByRole("button", { name: "Open" });
    act(() => {
      fireEvent.click(open);
    });
    expect(closeSnackbar).toHaveBeenCalledWith("toast-1");
    expect(screen.getByText("changes page")).toBeInTheDocument();
  });

  it("stops keeping a saved one when Saved is clicked", async () => {
    vi.mocked(axios.delete).mockResolvedValue({
      data: { result: { id: "e1", saved_at: null } },
    });
    const { onChanged } = renderButton({ saved: SAVED_AT });
    expect(button()).toHaveTextContent(/^Saved$/);
    expect(button()).toHaveAttribute("aria-pressed", "true");
    // Its tooltip says what a click does now.
    fireEvent.mouseOver(button());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(SAVED_TIP);
    expect(screen.getByRole("tooltip")).not.toHaveTextContent(SAVE_TIP);
    fireEvent.click(button());
    await waitFor(() => expect(button()).toHaveTextContent(/^Save$/));
    expect(axios.delete).toHaveBeenCalledWith(SAVED_PATH);
    expect(axios.post).not.toHaveBeenCalled();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith(
      Events.whyActionClicked,
      expect.objectContaining({ action: "unsave" }),
    );
  });

  it("says why a save failed, and stays as it was", async () => {
    vi.mocked(axios.post).mockRejectedValue({ statusCode: 400 });
    const { onChanged } = renderButton();
    fireEvent.click(button());
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't save this explanation.",
        { variant: "error" },
      ),
    );
    expect(button()).toHaveTextContent(/^Save$/);
    expect(button()).toBeEnabled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("says nothing once the page has moved on, and has the one left read again", async () => {
    let answer;
    vi.mocked(axios.post).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { invalidate, onChanged, unmount } = renderButton();
    fireEvent.click(button());
    await waitFor(() => expect(axios.post).toHaveBeenCalledWith(SAVED_PATH));
    // The page moves to another explanation before the save answers.
    unmount();
    await act(async () => {
      answer({ data: { result: { id: "e1", saved_at: SAVED_AT } } });
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    // The page's read is of the next explanation now.
    expect(onChanged).not.toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: whyListKeys.list("p1"),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: whyKeys.explanation("e1"),
    });
  });

  it("is off for a Viewer, who is told why", async () => {
    renderButton({ role: "Viewer" });
    expect(button()).toBeDisabled();
    fireEvent.click(button());
    expect(axios.post).not.toHaveBeenCalled();
    fireEvent.mouseOver(button().parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      VIEWER_CANT_SAVE,
    );
  });
});
