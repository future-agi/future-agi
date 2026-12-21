import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { act, cleanup, render } from "@testing-library/react";

const n = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("notistack", () => n);

import {
  boardToast,
  dismissBoardToasts,
  useDismissToastsOnLeave,
} from "../boardToast";

let go;
function Page() {
  useDismissToastsOnLeave();
  go = useNavigate();
  return null;
}
const mount = (path) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <Page />
    </MemoryRouter>,
  );

beforeEach(() => vi.clearAllMocks());
afterEach(() => {
  cleanup();
  dismissBoardToasts(null);
});

describe("board toasts", () => {
  it("shows a success toast under its own key", () => {
    boardToast("Saved", "/a");
    expect(n.enqueueSnackbar).toHaveBeenCalledWith(
      "Saved",
      expect.objectContaining({
        variant: "success",
        key: expect.any(String),
      }),
    );
  });

  it("closes a toast when the page moves on, and keeps one made for the new page", () => {
    mount("/a");
    boardToast("Old", "/a");
    boardToast("New", "/b");
    const [oldKey] = n.enqueueSnackbar.mock.calls[0].slice(1).map((o) => o.key);
    const newKey = n.enqueueSnackbar.mock.calls[1][1].key;
    act(() => go("/b"));
    expect(n.closeSnackbar).toHaveBeenCalledWith(oldKey);
    expect(n.closeSnackbar).not.toHaveBeenCalledWith(newKey);
  });

  it("closes the leftovers when the leaderboard screens are left", () => {
    const view = mount("/a");
    boardToast("Leftover", "/not-this-page");
    const key = n.enqueueSnackbar.mock.calls[0][1].key;
    view.unmount();
    expect(n.closeSnackbar).toHaveBeenCalledWith(key);
  });

  it("closes every toast on demand", () => {
    boardToast("One", "/a");
    boardToast("Two", "/a");
    dismissBoardToasts(null);
    expect(n.closeSnackbar).toHaveBeenCalledTimes(2);
  });
});
