/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, width, ...rest }) => (
    <span data-icon={icon} data-width={width} {...rest} />
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src, width, ...rest }) => (
    <span data-svg-src={src} data-width={width} {...rest} />
  ),
}));

vi.mock("../useInviteAccess", () => ({
  useInviteAccess: () => ({
    isOwner: true,
    canInvite: true,
    opensMembers: true,
    countsInvite: true,
  }),
}));

vi.mock("../useModelRoutes", () => ({
  useModelRoutes: () => ({
    creditsOn: true,
    noOwnModel: true,
    canAddProviderKey: true,
    canCreateGatewayKey: true,
  }),
}));

vi.mock("../setup-steps/InitialSetupOptions/KeySection", () => ({
  default: () => <div data-testid="key-section" />,
}));
vi.mock("../setup-steps/InitialSetupOptions/CreateFirstDataset", () => ({
  default: () => <div />,
}));
vi.mock("../setup-steps/InitialSetupOptions/CreateFirstEvaluation", () => ({
  default: () => <div />,
}));
vi.mock("../setup-steps/InitialSetupOptions/RunFirstExperiment", () => ({
  default: () => <div />,
}));
vi.mock(
  "../setup-steps/InitialSetupOptions/SetupObsabilityInApplication",
  () => ({
    default: () => <div />,
  }),
);
vi.mock("../setup-steps/InitialSetupOptions/InviteTeamMembers", () => ({
  default: () => <div />,
}));
vi.mock("../setup-steps/InitialSetupOptions/CompleteSetup", () => ({
  default: () => <div />,
}));
vi.mock("../setup-steps/InitialSetupOptions/BottomAction", () => ({
  default: () => <div data-testid="bottom-action" />,
}));

import InitialSetup from "../setup-steps/InitialSetup";
import InitialSetupOptions from "../setup-steps/InitialSetupOptions/InitialSetupOptions";
import ModelRoutes from "../ModelRoutes";

const makeTheme = (mode = "dark") => createTheme({ palette: palette(mode) });

describe("InitialSetup step icons and completion state", () => {
  it("renders a Solar checkmark (never ic_evaluate.svg) centered inside completed step icon boxes", () => {
    const { container } = render(
      <ThemeProvider theme={makeTheme("dark")}>
        <InitialSetup
          currentLabel="addKeys"
          setCurrentLabel={vi.fn()}
          data={{
            observe: true,
            dataset: true,
            evaluation: true,
            experiment: true,
            keys: false,
            invite: true,
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("5 of 6 done")).toBeInTheDocument();

    const completedIcon = screen.getByTestId(
      "setup-step-complete-icon-SetupObsabilityInApplication",
    );
    expect(completedIcon).toHaveAttribute("data-icon", "solar:check-linear");

    expect(
      container.querySelector('[data-svg-src*="ic_evaluate.svg"]'),
    ).toBeNull();

    const completedIconBox = screen.getByTestId(
      "setup-step-icon-SetupObsabilityInApplication",
    );
    expect(completedIconBox).toHaveStyle({
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
      width: "28px",
      height: "28px",
    });

    const activeIconBox = screen.getByTestId("setup-step-icon-addKeys");
    expect(activeIconBox).toHaveStyle({
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
    });
    expect(
      activeIconBox.querySelector('[data-svg-src="/assets/icons/navbar/ic_lock.svg"]'),
    ).not.toBeNull();
  });

  it("marks Add model provider keys done and shows 6 of 6 done when keys is true", () => {
    render(
      <ThemeProvider theme={makeTheme("dark")}>
        <InitialSetup
          currentLabel="addKeys"
          setCurrentLabel={vi.fn()}
          data={{
            observe: true,
            dataset: true,
            evaluation: true,
            experiment: true,
            keys: true,
            invite: true,
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("6 of 6 done")).toBeInTheDocument();
    const keysButton = screen.getByRole("button", {
      name: /Add model provider keys/i,
    });
    expect(keysButton).toHaveTextContent("Done");
  });
});

describe("InitialSetupOptions completed step banner", () => {
  it("renders a Solar check circle icon (never ic_evaluate.svg) beside 'This step is done.'", () => {
    const { container } = render(
      <ThemeProvider theme={makeTheme("dark")}>
        <InitialSetupOptions
          currentLabel="addKeys"
          setCurrentLabel={vi.fn()}
          data={{ keys: true }}
          refetchChecks={vi.fn()}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("This step is done.")).toBeInTheDocument();
    expect(screen.getByTestId("step-done-check-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
    expect(
      container.querySelector('[data-svg-src*="ic_evaluate.svg"]'),
    ).toBeNull();
  });
});

describe("ModelRoutes links", () => {
  it.each(["light", "dark"])(
    "uses the text.link token for Gateway and provider key links in %s mode",
    (mode) => {
      const theme = makeTheme(mode);
      render(
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <ModelRoutes
              sentence="Your organization has Future AGI credits, so there are two ways to call models."
              onAddProviderKey={vi.fn()}
            />
          </MemoryRouter>
        </ThemeProvider>,
      );

      const gatewayLink = screen.getByRole("link", {
        name: "Create a Gateway API key",
      });
      expect(gatewayLink).toHaveAttribute(
        "href",
        "/dashboard/gateway/keys?create=1",
      );
      expect(gatewayLink).toHaveStyle({ color: theme.palette.text.link });

      const providerLink = screen.getByRole("button", {
        name: "Add a provider key",
      });
      expect(providerLink).toHaveStyle({ color: theme.palette.text.link });
    },
  );
});
