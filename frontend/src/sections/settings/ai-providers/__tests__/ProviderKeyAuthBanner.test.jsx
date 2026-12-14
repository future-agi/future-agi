import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { fDateTimeLocal } from "src/utils/format-time";
import ProviderKeyAuthBanner from "../ProviderKeyAuthBanner";

const TITLE = "OpenAI rejected the saved API key";
const NEXT_STEP =
  "Runs and evaluations that use this key may fail until you replace it.";
const FAILED_AT = "2026-12-09T10:30:00Z";

// Key material a provider row can sit beside; none of it may reach the page.
const KEY = "sk-live-4f9a2b7c1d0e8f6a";
const MASKED_KEY = "sk-li****8f6a";
const ERROR_CLASS = "AuthenticationError";
const PROVIDER_MESSAGE = `Incorrect API key provided: ${KEY}`;

const REJECTED = {
  provider: "openai",
  display_name: "OpenAI",
  has_key: true,
  masked_key: MASKED_KEY,
  maskedKey: MASKED_KEY,
  key: KEY,
  auth_failed_at: FAILED_AT,
  auth_error_class: ERROR_CLASS,
  message: PROVIDER_MESSAGE,
};
const ACCEPTED = {
  provider: "anthropic",
  display_name: "Anthropic",
  has_key: true,
  masked_key: "sk-an****9xyz",
  auth_failed_at: null,
};
const NO_KEY = {
  provider: "typesafe",
  display_name: "TypeSafe",
  has_key: false,
  masked_key: null,
  auth_failed_at: null,
};

const rejectionAlerts = () =>
  screen
    .queryAllByRole("alert")
    .filter((node) => node.textContent.includes("rejected the saved API key"));

describe("ProviderKeyAuthBanner", () => {
  it("warns about a rejected key with the provider name and when it was last rejected", () => {
    render(<ProviderKeyAuthBanner providers={[NO_KEY, REJECTED, ACCEPTED]} />);
    const time = fDateTimeLocal(FAILED_AT);
    expect(time).not.toBe("");
    const [banner, ...others] = rejectionAlerts();
    expect(others).toEqual([]);
    expect(banner).toHaveTextContent(TITLE);
    expect(banner).toHaveTextContent(`Last rejected ${time}. ${NEXT_STEP}`);
    expect(banner.textContent).not.toContain(FAILED_AT);
  });

  it("shows one warning per rejected key", () => {
    render(
      <ProviderKeyAuthBanner
        providers={[
          REJECTED,
          { ...ACCEPTED, auth_failed_at: "2026-12-08T22:05:00Z" },
        ]}
      />,
    );
    expect(rejectionAlerts().map((node) => node.textContent)).toEqual([
      expect.stringContaining(TITLE),
      expect.stringContaining("Anthropic rejected the saved API key"),
    ]);
  });

  it("shows nothing when no saved key was rejected", () => {
    render(<ProviderKeyAuthBanner providers={[NO_KEY, ACCEPTED]} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(/rejected/)).not.toBeInTheDocument();
  });

  it("shows nothing before the provider list has loaded", () => {
    render(<ProviderKeyAuthBanner providers={undefined} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("never shows the key, the masked key, the error class or a provider message", () => {
    render(<ProviderKeyAuthBanner providers={[REJECTED]} />);
    expect(rejectionAlerts()).toHaveLength(1);
    // The whole document, attributes included, not only the visible text.
    const page = document.body.innerHTML;
    for (const secret of [KEY, MASKED_KEY, ERROR_CLASS, PROVIDER_MESSAGE]) {
      expect(page).not.toContain(secret);
    }
  });

  it.each([
    ["has no time zone", "2026-12-09T10:30:00"],
    ["is not a calendar date", "2026-02-30T10:30:00Z"],
    ["is not a time", "last tuesday"],
  ])("leaves out a time that %s and never shows the raw value", (_, value) => {
    render(
      <ProviderKeyAuthBanner
        providers={[{ ...REJECTED, auth_failed_at: value }]}
      />,
    );
    const [banner] = rejectionAlerts();
    expect(banner).toHaveTextContent(TITLE);
    expect(banner).toHaveTextContent(NEXT_STEP);
    expect(banner).not.toHaveTextContent("Last rejected");
    expect(banner.textContent).not.toContain(value);
  });

  it("goes away when the provider status no longer reports a rejection", () => {
    const { rerender } = render(
      <ProviderKeyAuthBanner providers={[REJECTED, ACCEPTED]} />,
    );
    expect(rejectionAlerts()).toHaveLength(1);
    rerender(
      <ProviderKeyAuthBanner
        providers={[{ ...REJECTED, auth_failed_at: null }, ACCEPTED]}
      />,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
