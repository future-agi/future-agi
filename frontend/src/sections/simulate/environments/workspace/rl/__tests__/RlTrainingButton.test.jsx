import { describe, it, expect, vi } from "vitest";
import { renderWithRouter, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";

const access = { current: {} };
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => access.current,
}));

const { default: RlTrainingButton } = await import("../RlTrainingButton");
const { accessPollMs } = await import("../rlPolling");
const { default: rlNotReadyReason } = await import("../rlNotReadyReason");

const Search = () => <output>{useLocation().search}</output>;
const renderButton = (props = {}) =>
  renderWithRouter(
    <>
      <RlTrainingButton envId="env-1" {...props} />
      <Search />
    </>,
    { route: "/env?tab=runs" },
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

  it("re-checks every 30s only while a session is live", () => {
    expect(accessPollMs({ sessions: [{ status: "running" }] })).toBe(30000);
    expect(accessPollMs({ sessions: [{ status: "complete" }] })).toBe(false);
  });

  it("opens the drawer by setting rlSetup and keeps the tab", async () => {
    access.current = {};
    renderButton();
    await userEvent.click(screen.getByRole("button", { name: "RL training" }));
    expect(screen.getByRole("status")).toHaveTextContent("?tab=runs&rlSetup=1");
  });

  it("stays disabled with Run's reason until the build is ready", async () => {
    access.current = {};
    expect(rlNotReadyReason("ready")).toBeNull();
    renderButton({ disabledReason: rlNotReadyReason("building") });
    const button = screen.getByRole("button", { name: "RL training" });
    expect(button).toBeDisabled();
    await userEvent.hover(button.parentElement);
    expect(
      await screen.findByText("Environment is still being built…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("?tab=runs");
    expect(screen.getByRole("status")).not.toHaveTextContent("rlSetup");
  });
});
