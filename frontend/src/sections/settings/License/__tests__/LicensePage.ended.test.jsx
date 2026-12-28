import React from "react";
import { render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";

import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import LicensePage from "../LicensePage";

const ENDED = "2026-11-15T12:00:00Z";
const GRACE_ENDS = "2027-02-13T12:00:00Z";
const day = (text) => new Date(text).toLocaleDateString();

const feature = (display_name, reason_code = null) => ({
  display_name,
  allowed: !reason_code,
  reason_code,
});

function show(license_state, { license, features = {} } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      deployment_flavor: "self_hosted_ee_image",
      license_state,
      license: {
        issued_to: "Example Org",
        band: "business",
        license_type: "production",
        expires_at: ENDED,
        grace_ends_at: GRACE_ENDS,
        features_count: 3,
        state: license_state,
        ...license,
      },
      instance_id: "00000000-0000-0000-0000-000000000000",
      features,
    },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <LicensePage />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}
const under = (title) => within(screen.getByText(title).parentElement);

describe("License page, what the state means", () => {
  it("names the last day of the grace period", () => {
    show("grace");
    expect(screen.getByRole("alert")).toHaveTextContent(
      `This license ended on ${day(ENDED)}. Its features stay on until ${day(GRACE_ENDS)}.`,
    );
    expect(
      screen.getByText("Grace period until").nextElementSibling,
    ).toHaveTextContent(day(GRACE_ENDS));
    expect(screen.getByRole("link", { name: "Talk to us" })).toHaveAttribute(
      "href",
    );
  });

  it.each([
    ["expired", `This license ended on ${day(ENDED)}.`],
    ["trial_expired", `This trial ended on ${day(ENDED)}.`],
    ["invalid", "Check that EE_LICENSE_KEY is the whole key we sent you"],
  ])("says for %s what is off and what helps", (state, text) => {
    show(state, { license: { grace_ends_at: null } });
    expect(screen.getByRole("alert")).toHaveTextContent(text);
    expect(
      screen.getByRole("link", { name: "Talk to us" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Grace period until")).toBeNull();
  });

  it.each(["active", "trial_active"])("has nothing to say for %s", (state) => {
    show(state);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("Grace period until")).toBeNull();
  });

  it("tells what is on, what is off and what the license does not hold", () => {
    show("active", {
      features: {
        datasets: feature("Datasets"),
        protect: feature("Protect", "LICENSE_FEATURE_MISSING"),
        falcon: feature("Falcon", "SERVICE_UNAVAILABLE"),
      },
    });
    expect(under("Switched on").getByText("Datasets")).toBeInTheDocument();
    expect(under("Switched off").getByText("Falcon")).toBeInTheDocument();
    expect(
      under("Not in this license").getByText("Protect"),
    ).toBeInTheDocument();
  });

  it("calls nothing missing from a license that has ended", () => {
    show("expired", {
      features: {
        datasets: feature("Datasets"),
        protect: feature("Protect", "LICENSE_EXPIRED"),
      },
    });
    expect(under("Switched off").getByText("Protect")).toBeInTheDocument();
    expect(screen.queryByText("Not in this license")).toBeNull();
  });
});
