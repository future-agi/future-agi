// @vitest-environment jsdom
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ViewMenu from "../ViewMenu";

afterEach(cleanup);

const mount = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ViewMenu surface="disabled-test" sections={false} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

describe("View menu disabled prop", () => {
  it.each([
    ["full button", { iconOnly: false }],
    ["icon button", { iconOnly: true }],
  ])("disables the %s and does not open", (_, props) => {
    mount({ ...props, disabled: true });
    const trigger = screen.getByRole("button", { name: /view/i });
    expect(trigger).toBeDisabled();
    fireEvent.click(trigger);
    expect(screen.queryByRole("dialog", { name: "View options" })).toBeNull();
  });

  it("stays enabled by default", () => {
    mount({ iconOnly: false });
    expect(screen.getByRole("button", { name: /view/i })).not.toBeDisabled();
  });
});
