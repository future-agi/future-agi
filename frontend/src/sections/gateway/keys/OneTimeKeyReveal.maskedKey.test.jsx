import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

import OneTimeKeyReveal from "./OneTimeKeyReveal";
import { API_KEY_ENV } from "../overview/quickstart";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({
    isLoading: false,
    data: {
      providers: [
        {
          id: "openai",
          name: "OpenAI",
          pushed: true,
          healthy: true,
          status: "healthy",
          request_count: 20,
          models: ["gpt-4o"],
        },
      ],
    },
  }),
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined }),
  useManagedCatalog: () => ({ data: undefined }),
}));

// R-LIT synthetic: visibly fake one-time secrets and a fake public gateway URL.
const SECRET = "fake-key-one";
const NEXT_SECRET = "fake-key-two";
const URL_FIXTURE = "https://gateway.example.test/v1";

const makeReveal = (secret = SECRET, name = "ci-reader") => ({
  name,
  secret,
  gatewayKeyId: "key-1",
  notes: [],
  allowedModels: [],
  allowedProviders: [],
});

function ui(reveal) {
  return (
    <OneTimeKeyReveal
      reveal={reveal}
      baseUrl={URL_FIXTURE}
      requestBaseUrl={URL_FIXTURE}
      gatewayId="gw-1"
      onDone={() => {}}
    />
  );
}

let writeText;
beforeEach(() => {
  writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});
afterEach(() => {
  delete navigator.clipboard;
});

const dialogText = () => document.body.textContent;

describe("OneTimeKeyReveal: the key is masked until shown", () => {
  it("puts no key text in the page on open, snippet included", () => {
    render(ui(makeReveal()));
    expect(dialogText()).not.toContain(SECRET);
    expect(dialogText()).toContain("export ");
    expect(screen.getByRole("button", { name: "Show key" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByLabelText(/key is hidden/i)).toBeInTheDocument();
  });

  it("shows the key everywhere after Show key and hides it again", () => {
    render(ui(makeReveal()));
    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    expect(screen.getByRole("button", { name: "Hide key" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText(SECRET, { selector: "code" })).toBeInTheDocument();
    expect(dialogText()).toContain(`export ${API_KEY_ENV}='${SECRET}'`);
    fireEvent.click(screen.getByRole("button", { name: "Hide key" }));
    expect(dialogText()).not.toContain(SECRET);
  });

  it("copies the real key while hidden and after showing", async () => {
    render(ui(makeReveal()));
    fireEvent.click(screen.getByRole("button", { name: "Copy key" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(SECRET));
    expect(dialogText()).not.toContain(SECRET);
    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    fireEvent.click(screen.getByRole("button", { name: "Copy key" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(2));
    expect(writeText).toHaveBeenLastCalledWith(SECRET);
  });

  it("copies the request with the real secret while the key is hidden", async () => {
    render(ui(makeReveal()));
    fireEvent.click(screen.getByRole("button", { name: /^Copy .* request$/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain(`'${SECRET}'`);
    expect(dialogText()).not.toContain(SECRET);
  });

  it("starts hidden again for a new key", () => {
    const { rerender } = render(ui(makeReveal()));
    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    expect(dialogText()).toContain(SECRET);
    rerender(ui(makeReveal(NEXT_SECRET, "second")));
    expect(dialogText()).not.toContain(NEXT_SECRET);
    expect(
      screen.getByRole("button", { name: "Show key" }),
    ).toBeInTheDocument();
  });
});
