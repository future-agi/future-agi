import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  enqueueSnackbar: vi.fn(),
  login: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    invite: {
      accept_invitation: (uuid, token) => `/invite/${uuid}/${token}/`,
    },
  },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useLocation: () => ({ state: null }),
  };
});

vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ uuid: "invite-uuid", token: "expired-token" }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login, logout: mocks.logout }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

import InviteAcceptedPage from "../invite-accepted";

const renderPage = () => render(<InviteAcceptedPage />);

describe("InviteAcceptedPage expired link recovery", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockRejectedValue({ status: 400, error: "Expired invite link" });
  });

  it("offers the Request a new link action and navigates to forgot password", async () => {
    renderPage();

    expect(await screen.findByText("Invite link expired")).toBeInTheDocument();

    const requestNewLink = screen.getByRole("button", {
      name: "Request a new link",
    });
    expect(requestNewLink).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /go to forgot password/i }),
    ).not.toBeInTheDocument();

    fireEvent.click(requestNewLink);
    await waitFor(() => {
      expect(mocks.navigate).toHaveBeenCalledWith(
        paths.auth.jwt["forget-password"],
      );
    });
  });
});
