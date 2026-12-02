import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import { normalizeProviderStatus } from "src/components/custom-model-dropdown/KeysHelper";
import ProviderKeyAuthBanner, {
  rejectedProviderKeys,
} from "../ProviderKeyAuthBanner";

const FAILED_AT = "2026-12-01T08:30:00Z";
const UNREADABLE_AT = "not-a-date";

// Fixed output so the assertion does not depend on the runner's timezone.
// Like the real helper, a value it cannot read formats to "".
vi.mock("src/utils/format-time", async (importOriginal) => ({
  ...(await importOriginal()),
  fDateTime: (value) => (value === "not-a-date" ? "" : `formatted(${value})`),
}));
const MASKED_KEY = "sk-a**********wxyz";

// A provider-status row as the endpoint returns it.
const row = (overrides) => ({
  provider: "openai",
  display_name: "OpenAI",
  has_key: true,
  masked_key: MASKED_KEY,
  logo_url: null,
  type: "text",
  id: "key-1",
  auth_failed_at: null,
  ...overrides,
});

// The rows as the AI Providers page passes them: through the page's own
// normalizeProviderStatus, so these tests also prove it keeps the field.
const renderBanner = (rows) =>
  render(
    <ProviderKeyAuthBanner providers={rows.map(normalizeProviderStatus)} />,
  );

describe("ProviderKeyAuthBanner", () => {
  it("names each provider whose saved key was rejected and when", () => {
    renderBanner([
      row({ auth_failed_at: FAILED_AT }),
      row({
        provider: "anthropic",
        display_name: "Anthropic",
        id: "key-2",
        auth_failed_at: null,
      }),
    ]);

    const [alert, ...others] = screen.getAllByRole("alert");
    expect(others).toHaveLength(0);
    expect(alert).toHaveTextContent("OpenAI rejected the saved API key");
    expect(alert).toHaveTextContent(`last failed formatted(${FAILED_AT})`);
    expect(alert).toHaveTextContent("Save a valid OpenAI key");
    expect(alert).not.toHaveTextContent("Anthropic");
    expect(alert).not.toHaveTextContent(MASKED_KEY);
  });

  it("falls back to the provider id when there is no display name", () => {
    renderBanner([
      row({ provider: "groq", display_name: "", auth_failed_at: FAILED_AT }),
    ]);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "groq rejected the saved API key",
    );
  });

  it("leaves the time out when the failure time cannot be read", () => {
    renderBanner([row({ auth_failed_at: UNREADABLE_AT })]);

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("OpenAI rejected the saved API key.");
    expect(alert).not.toHaveTextContent("last failed");
  });

  it("shows nothing when every saved key is healthy", () => {
    renderBanner([row({ auth_failed_at: null })]);

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows nothing when the backend does not send the failure field", () => {
    const legacy = row();
    delete legacy.auth_failed_at;
    renderBanner([legacy]);

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows nothing for a provider without a saved key", () => {
    renderBanner([
      row({
        has_key: false,
        id: null,
        masked_key: null,
        auth_failed_at: FAILED_AT,
      }),
    ]);

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows nothing before the provider list has loaded", () => {
    render(<ProviderKeyAuthBanner providers={undefined} />);

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("rejectedProviderKeys", () => {
  it("keeps only saved keys with a failure time", () => {
    const legacy = row({ provider: "legacy" });
    delete legacy.auth_failed_at;
    const rows = [
      row({ provider: "rejected", auth_failed_at: FAILED_AT }),
      row({ provider: "healthy", auth_failed_at: null }),
      legacy,
      row({ provider: "unsaved", has_key: false, auth_failed_at: FAILED_AT }),
    ].map(normalizeProviderStatus);

    expect(rejectedProviderKeys(rows)).toEqual([rows[0]]);
  });

  it("returns an empty list for a missing list", () => {
    expect(rejectedProviderKeys(undefined)).toEqual([]);
    expect(rejectedProviderKeys(null)).toEqual([]);
  });
});
