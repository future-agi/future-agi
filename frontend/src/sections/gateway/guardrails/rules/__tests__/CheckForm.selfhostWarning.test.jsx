import React from "react";
import { describe, expect, it, vi, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import CheckForm from "../CheckForm";
import { PARTNER_CHECKS_A } from "../../catalog/partner-checks-a";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn().mockResolvedValue({ data: { result: [] } }) },
  endpoints: {
    gateway: {
      protectTemplates: "/agentcc/protect-templates/",
    },
  },
}));

const futureAgiMeta = PARTNER_CHECKS_A.find(
  (check) => check.name === "futureagi-eval",
);

const baseValues = (baseUrl) => ({
  enabled: true,
  action: "block",
  threshold: 0.5,
  fields: {
    eval_ids: ["1"],
    api_key: "",
    secret_key: "",
    base_url: baseUrl,
  },
  storedSecrets: {},
});

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
  return {
    ...result,
    rerender: (nextUi) =>
      result.rerender(
        <QueryClientProvider client={client}>{nextUi}</QueryClientProvider>,
      ),
  };
}

describe("Rules CheckForm Future AGI Eval self-hosted Base URL warning", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("warns self-hosted users when Base URL points to *.futureagi.com", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "gateway.internal.test",
    });

    renderWithQuery(
      <CheckForm
        meta={futureAgiMeta}
        checkName="futureagi-eval"
        values={baseValues("https://api.futureagi.com")}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.getByTestId("selfhost-cloud-base-url-warning"),
    ).toBeInTheDocument();
  });

  it("does not warn self-hosted users when Base URL is empty or local", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "localhost",
    });

    const { rerender } = renderWithQuery(
      <CheckForm
        meta={futureAgiMeta}
        checkName="futureagi-eval"
        values={baseValues("")}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();

    rerender(
      <CheckForm
        meta={futureAgiMeta}
        checkName="futureagi-eval"
        values={baseValues("http://localhost:8000")}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();
  });

  it("does not warn on Future AGI Cloud origins", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "app.futureagi.com",
    });

    renderWithQuery(
      <CheckForm
        meta={futureAgiMeta}
        checkName="futureagi-eval"
        values={baseValues("https://api.futureagi.com")}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();
  });
});
