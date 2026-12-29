import React, { useState } from "react";
import { expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import AllowedProvidersField from "./AllowedProvidersField";

vi.mock("./hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({ options: ["openai"], labelFor: (id) => id }),
}));

it("adds a typed provider when focus leaves the field", async () => {
  const user = userEvent.setup();
  const onChange = vi.fn();
  render(
    <>
      <AllowedProvidersField value={[]} onChange={onChange} />
      <button type="button">Continue</button>
    </>,
  );

  await user.type(
    screen.getByRole("combobox", { name: "Allowed providers" }),
    "anthropic",
  );
  await user.tab();
  expect(screen.getByRole("button", { name: "Continue" })).toHaveFocus();
  expect(onChange).toHaveBeenCalledExactlyOnceWith(["anthropic"]);
});

it("keeps the picked provider when focus leaves the open list", async () => {
  const user = userEvent.setup();
  const onChange = vi.fn();
  const Harness = () => {
    const [value, setValue] = useState([]);
    return (
      <AllowedProvidersField
        value={value}
        onChange={(next) => {
          onChange(next);
          setValue(next);
        }}
      />
    );
  };
  render(<Harness />);

  await user.click(screen.getByRole("combobox", { name: "Allowed providers" }));
  await user.click(screen.getByRole("option", { name: "openai" }));
  expect(screen.getByRole("listbox")).toBeInTheDocument();
  await user.tab();

  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  expect(onChange).toHaveBeenCalledExactlyOnceWith(["openai"]);
});
