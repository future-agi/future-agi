import React from "react";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import RoutingConfigView from "./RoutingConfigView";

const update = vi.hoisted(() => ({ mutate: vi.fn() }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: update.mutate, isPending: false }),
}));
vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: () => null,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const CONFIG = { routing: { strategy: "weighted" } };
const show = () =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter initialEntries={["/providers/routing"]}>
        <Link to="/providers" replace>
          Keys
        </Link>
        <Routes>
          <Route
            path="/providers/routing"
            element={<RoutingConfigView config={CONFIG} gatewayId="g" />}
          />
          <Route path="/providers" element={<div>the list of keys</div>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
const strategy = () => screen.getByLabelText("Default strategy");
const choose = async (user, name) => {
  await user.click(strategy());
  await user.click(await screen.findByRole("option", { name }));
};

describe("Providers > Routing with an unsaved change", () => {
  beforeEach(() => {
    update.mutate.mockReset();
  });

  it("says so in a bar that stays in view, and puts everything back on Discard", async () => {
    const user = userEvent.setup();
    show();
    expect(screen.queryByTestId("routing-save-bar")).toBeNull();
    const before = strategy().textContent;

    await choose(user, /Round robin/i);
    const bar = screen.getByTestId("routing-save-bar");
    expect(bar).toHaveTextContent(
      "You have unsaved changes. The gateway routes as before until you save.",
    );
    expect(bar).toHaveStyle({ position: "sticky", bottom: "16px" });

    await user.click(within(bar).getByRole("button", { name: "Discard" }));
    expect(strategy()).toHaveTextContent(before);
    expect(screen.queryByTestId("routing-save-bar")).toBeNull();
    expect(update.mutate).not.toHaveBeenCalled();
  });

  it("asks before another tab drops the change", async () => {
    const user = userEvent.setup();
    show();
    await choose(user, /Round robin/i);

    await user.click(screen.getByText("Keys"));
    let dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Discard unsaved routing changes?");
    await user.click(
      within(dialog).getByRole("button", { name: "Keep editing" }),
    );
    expect(strategy()).toHaveTextContent(/Round robin/i);

    await user.click(screen.getByText("Keys"));
    dialog = await screen.findByRole("dialog");
    await user.click(
      within(dialog).getByRole("button", { name: "Discard changes" }),
    );
    expect(await screen.findByText("the list of keys")).toBeInTheDocument();
  });

  it("asks nothing without a change, or after the change is saved", async () => {
    const user = userEvent.setup();
    update.mutate.mockImplementation((_, { onSuccess }) => onSuccess());
    show();
    await choose(user, /Round robin/i);
    await user.click(
      screen.getByRole("button", { name: "Save routing config" }),
    );
    expect(screen.queryByTestId("routing-save-bar")).toBeNull();

    await user.click(screen.getByText("Keys"));
    expect(await screen.findByText("the list of keys")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
