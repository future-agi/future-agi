import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import RlRunFilters from "../RlRunFilters";
import { EMPTY_RL_FILTERS } from "../rlTraining.constants";

it("keeps letters typed while the last search is still reaching the URL", async () => {
  const onChange = vi.fn();
  const filters = (search) => (
    <RlRunFilters
      value={{ ...EMPTY_RL_FILTERS, search }}
      environments={[]}
      onChange={onChange}
    />
  );
  const { rerender } = render(filters(""));
  const box = screen.getByPlaceholderText("Search by run or environment");
  const type = (value) => fireEvent.change(box, { target: { value } });

  type("ret ");
  await waitFor(() =>
    expect(onChange).toHaveBeenCalledWith({
      ...EMPTY_RL_FILTERS,
      search: "ret",
    }),
  );
  type("reta");
  rerender(filters("ret"));
  expect(box).toHaveValue("reta");

  rerender(filters(""));
  expect(box).toHaveValue("");
});
