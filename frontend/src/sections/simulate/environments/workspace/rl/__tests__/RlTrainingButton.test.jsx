import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";

const access = { current: {} };
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => access.current,
}));

const { default: RlTrainingButton } = await import("../RlTrainingButton");

const Search = () => <output>{useLocation().search}</output>;
const renderButton = () =>
  render(
    <MemoryRouter initialEntries={["/env?tab=runs"]}>
      <RlTrainingButton envId="env-1" />
      <Search />
    </MemoryRouter>,
  );

describe("RlTrainingButton", () => {
  it("shows the live dot only while a session is running", () => {
    access.current = { data: { sessions: [{ status: "complete" }] } };
    const { unmount } = renderButton();
    expect(screen.queryByLabelText("Training run live")).toBeNull();
    unmount();
    access.current = {
      data: { sessions: [{ status: "complete" }, { status: "running" }] },
    };
    renderButton();
    expect(screen.getByLabelText("Training run live")).toBeInTheDocument();
  });

  it("opens the drawer by setting rlSetup and keeps the tab", async () => {
    access.current = {};
    renderButton();
    await userEvent.click(screen.getByRole("button", { name: "RL training" }));
    expect(screen.getByRole("status")).toHaveTextContent("?tab=runs&rlSetup=1");
  });
});
