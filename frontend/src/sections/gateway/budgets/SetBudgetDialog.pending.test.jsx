import React, { useState } from "react";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import { PENDING_SAVE_TIMEOUT_MS } from "../hooks/usePendingSave";
import SetBudgetDialog from "./SetBudgetDialog";

const { mutate, mutateAsync } = vi.hoisted(() => ({
  mutate: vi.fn(),
  mutateAsync: vi.fn(),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget() {
    const [isPending, setPending] = useState(false);
    return {
      mutate(payload, { onSuccess, onError }) {
        setPending(true);
        mutate(payload, {
          onSuccess: () => {
            setPending(false);
            onSuccess();
          },
          onError: (error) => {
            setPending(false);
            onError(error);
          },
        });
      },
      mutateAsync,
      isPending,
    };
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const closeDialog = vi.fn();

function Page() {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Start a draft
      </button>
      <SetBudgetDialog
        open={open}
        onClose={() => {
          closeDialog();
          setOpen(false);
        }}
        gatewayId="gw"
      />
    </>
  );
}

function holdRequests() {
  const requests = [];
  mutate.mockImplementation((payload, { onSuccess, onError }) => {
    requests.push({ payload, resolve: onSuccess, reject: onError });
  });
  mutateAsync.mockImplementation(
    (payload) =>
      new Promise((resolve, reject) => {
        requests.push({ payload, resolve, reject });
      }),
  );
  return requests;
}

const button = (name) => screen.getByRole("button", { name });
const limit = () => screen.getByLabelText(/Limit \(\$\)/);
const choose = (name) => {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: /Budget level/ }));
  fireEvent.click(screen.getByRole("option", { name }));
};
const setLimit = (value) => fireEvent.change(limit(), { target: { value } });

function startSave() {
  choose("Organization");
  setLimit("302");
  fireEvent.click(button("Save"));
}

afterEach(() => {
  vi.useRealTimers();
  vi.resetAllMocks();
});

it("does not close or reset a reopened draft when the earlier save succeeds", async () => {
  const requests = holdRequests();
  render(<Page />);
  startSave();
  fireEvent.click(button("Cancel"));
  fireEvent.click(await screen.findByRole("button", { name: "Start a draft" }));
  choose("Hard limit");
  setLimit("716");

  await act(async () => requests[0].resolve());

  expect(closeDialog).toHaveBeenCalledExactlyOnceWith();
  expect(limit()).toHaveValue(716);
  expect(
    screen.getByRole("combobox", { name: /Budget level/ }),
  ).toHaveTextContent("Hard limit");
  expect(button("Save")).toBeEnabled();
  expect(requests).toHaveLength(1);
});

it("keeps edits to the open draft while a save is pending and can save them next", async () => {
  const requests = holdRequests();
  render(<Page />);
  startSave();
  expect(button("Saving...")).toBeDisabled();
  setLimit("611");
  await act(async () => requests[0].resolve());

  expect(closeDialog).not.toHaveBeenCalled();
  expect(limit()).toHaveValue(611);
  expect(screen.getByRole("status")).toHaveTextContent(
    "Saved. Your newer changes are not saved yet.",
  );
  expect(requests.map(({ payload }) => payload.config.limit)).toEqual([302]);
  fireEvent.click(button("Save"));
  expect(requests.map(({ payload }) => payload.config.limit)).toEqual([
    302, 611,
  ]);
  await act(async () => requests[1].resolve());
  expect(
    await screen.findByRole("button", { name: "Start a draft" }),
  ).toBeVisible();
});

it("offers a retry when no reply arrives and ignores a late refusal after retrying", async () => {
  vi.useFakeTimers();
  const requests = holdRequests();
  render(<Page />);
  startSave();
  act(() => vi.advanceTimersByTime(PENDING_SAVE_TIMEOUT_MS));

  expect(screen.getByRole("alert", { name: "Save status" })).toHaveTextContent(
    "The server did not reply. Your changes are still here. Try again.",
  );
  expect(limit()).toHaveValue(302);
  expect(button("Cancel")).toBeEnabled();
  expect(button("Close")).toBeEnabled();
  fireEvent.click(button("Try again"));
  expect(requests).toHaveLength(2);
  await act(async () => requests[0].reject(new Error("Earlier refusal")));
  expect(button("Saving...")).toBeDisabled();
  expect(screen.queryByText("Earlier refusal")).not.toBeInTheDocument();
  await act(async () => requests[1].resolve());
  act(() => vi.advanceTimersByTime(500));
  expect(button("Start a draft")).toBeVisible();
});
