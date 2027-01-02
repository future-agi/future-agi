import React from "react";
import { describe, expect, it } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ProviderLogo, {
  FUTURE_AGI_LOGO_SVG,
  GENERIC_PROVIDER_LOGO,
  resolveProviderLogo,
} from "../index";

describe("resolveProviderLogo", () => {
  it("resolves dark and light SVGs for major providers and never returns external URLs", () => {
    expect(resolveProviderLogo("openai", "light").src).toBe(
      "/assets/icons/apps/openai.svg",
    );
    expect(resolveProviderLogo("openai", "dark").src).toBe(
      "/assets/icons/apps/openai-dark.svg",
    );
    expect(resolveProviderLogo("anthropic", "dark").src).toBe(
      "/assets/icons/apps/anthropic-dark.svg",
    );
    expect(resolveProviderLogo("xai", "dark").src).toBe(
      "/assets/icons/apps/vendor-xai-dark.svg",
    );
    expect(resolveProviderLogo("deepgram", "light").src).toBe(
      "/assets/provider-logos/deepgram-2026.svg",
    );
    expect(
      resolveProviderLogo(
        {
          providers: "https://evil.example.com/logo.png",
          model_name: "gpt-5.4",
        },
        "light",
      ).src,
    ).toBe("/assets/icons/apps/openai.svg");
  });

  it("white-labels future_agi, turing, and managed upstream aliases to Future AGI mark", () => {
    for (const id of [
      "future_agi",
      "turing",
      "decision_model",
      "vercel",
      "vercel-managed",
    ]) {
      const spec = resolveProviderLogo(id, "dark");
      expect(spec.id).toBe("future_agi");
      expect(spec.label).toBe("Future AGI");
      expect(spec.kind).toBe("fagi");
      expect(spec.src).toBe(FUTURE_AGI_LOGO_SVG);
    }
  });

  it("infers provider from slash-delimited or prefix model names", () => {
    expect(
      resolveProviderLogo("openrouter/anthropic/claude-opus-4.6", "light").id,
    ).toBe("anthropic");
    expect(resolveProviderLogo("gemini-2.5-pro", "light").id).toBe("google");
    expect(resolveProviderLogo("turing_large", "light").id).toBe("future_agi");
  });
});

describe("ProviderLogo component", () => {
  it("renders bundled dark SVG in dark mode and falls back to monogram on img error", () => {
    const darkTheme = createTheme({ palette: { mode: "dark" } });
    const { container } = render(
      <ThemeProvider theme={darkTheme}>
        <ProviderLogo provider="openai" size={20} />
      </ThemeProvider>,
    );
    const img = container.querySelector("img");
    expect(img).toBeTruthy();
    expect(img.getAttribute("src")).toBe("/assets/icons/apps/openai-dark.svg");

    fireEvent.error(img);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toBe("OA");
  });

  it("renders Future AGI mask mark cleanly in both light and dark modes", () => {
    const { container } = render(<ProviderLogo provider="future_agi" size={16} />);
    expect(
      container.querySelector('[data-provider-logo="future_agi"]'),
    ).toBeTruthy();
    expect(container.querySelector("img")).toBeNull();
  });

  it("renders generic local icon for custom provider without remote URLs", () => {
    const { container } = render(<ProviderLogo provider="custom" size={16} />);
    const img = container.querySelector("img");
    expect(img).toBeTruthy();
    expect(img.getAttribute("src")).toBe(GENERIC_PROVIDER_LOGO);
  });

  it("renders monogram initials for unknown named vendors", () => {
    const { container } = render(
      <ProviderLogo provider="acme-labs" size={24} />,
    );
    expect(container.textContent).toBe("AL");
    expect(screen.queryByRole("img")).toBeNull();
  });
});
