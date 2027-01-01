import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import CustomModalKeyCard from "../CustomModalKeyCard";

vi.mock("src/utils/axios", () => ({
  default: { patch: vi.fn().mockResolvedValue({}) },
  endpoints: { settings: { customModal: { editCustomModel: "/edit/" } } },
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ role: "Owner" }) }));
vi.mock("../APIKeyReadOnlyView", () => ({ default: () => null }));
vi.mock("../CustomModalAvatar", () => ({ default: () => null }));
// Price history is covered by CustomModelPriceHistory.test.jsx.
vi.mock("../CustomModelPriceHistory", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

it("enables saving when an incomplete exponent is cleared without a value change", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CustomModalKeyCard
        data={{ id: "model-id", input_token_cost: 1, output_token_cost: 0 }}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit prices" }));
  const input = screen.getByLabelText(/Input token cost per million tokens/i);
  const save = screen.getByRole("button", { name: "Save prices" });

  // jsdom sanitizes "1e" to "" but doesn't implement badInput for typed text.
  const badInput = vi.spyOn(input.validity, "badInput", "get");
  badInput.mockReturnValue(true);
  fireEvent.input(input, { target: { value: "1e" } });
  expect(input.value).toBe("");
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(axios.patch).not.toHaveBeenCalled();

  badInput.mockReturnValue(false);
  fireEvent.input(input); // Clearing the displayed text leaves input.value === "".
  expect(save).toBeEnabled();
  fireEvent.click(save);
  await waitFor(() =>
    expect(axios.patch).toHaveBeenCalledExactlyOnceWith("/edit/", {
      id: "model-id",
      output_token_cost: 0,
      match_pattern: "",
      match_priority: 0,
    }),
  );
});
