import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { getGraphTooltipComponent } from "../graphUtils";
import { Field } from "src/sections/auth/signal/parts";
import ProviderKeyAuthBanner from "src/sections/settings/ai-providers/ProviderKeyAuthBanner";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

describe("Chart HTML escaping, masked password toggle, and bounded provider banners", () => {
  it("escapes HTML in optimization tooltip trial and series names", () => {
    const payload = '<img src=x onerror="alert(1)">';
    const html = getGraphTooltipComponent(payload, payload, 82.4, "#000000");

    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;");
  });

  it("keeps password input masked for session recording even when toggled to visible text", () => {
    render(<Field label="Password" name="password" eye value="secret" onChange={() => {}} />);

    const input = screen.getByLabelText("Password");
    expect(input).toHaveAttribute("type", "password");
    expect(input).toHaveClass(REPLAY_BLOCK_CLASS);
    expect(input).toHaveAttribute("data-sentry-mask", "");

    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(input).toHaveAttribute("type", "text");
    expect(input).toHaveClass(REPLAY_BLOCK_CLASS);
    expect(input).toHaveAttribute("data-sentry-mask", "");
  });

  it("bounds many rejected provider key banners inside a scrollable region", () => {
    const providers = Array.from({ length: 12 }, (_, idx) => ({
      provider: `provider-${idx}`,
      display_name: `Provider ${idx}`,
      auth_failed_at: "2026-12-10T10:00:00Z",
    }));

    render(<ProviderKeyAuthBanner providers={providers} />);

    const region = screen.getByRole("region", { name: "Rejected API keys" });
    expect(region).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(12);
    const styles = window.getComputedStyle(region);
    expect(styles.overflowY).toBe("auto");
    expect(styles.maxHeight).toBe("240px");
  });
});
