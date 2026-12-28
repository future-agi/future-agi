import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";
import { routesForKey } from "./keyRouteAccess";

const provider = (name, models) => ({
  id: name,
  name,
  display_name: name.toUpperCase(),
  pushed: true,
  healthy: true,
  request_count: 20,
  models,
});
const health = vi.hoisted(() => ({ providers: [] }));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({ isLoading: false, data: health }),
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined }),
  useManagedCatalog: () => ({ data: undefined }),
}));

const NO_ROUTE = /No configured route matches/;
const show = (key) =>
  render(
    <OneTimeKeyReveal
      reveal={{
        name: "k",
        secret: "fa-test",
        gatewayKeyId: "k1",
        notes: [],
        allowedModels: [],
        allowedProviders: [],
        ...key,
      }}
      baseUrl="https://g.example.test/v1"
      requestBaseUrl="https://g.example.test/v1"
      gatewayId="gw"
      onDone={() => {}}
    />,
  );

// The gateway takes "small" and "acme/small" for separate grants, and refuses a key
// for the one when a request names the other.
describe("the first request of a new key that is limited to a model", () => {
  it.each([
    [["small"], '"small"'],
    [["acme/small"], '"acme/small"'],
    [["small", "acme/small"], '"acme/small"'],
    [[], '"acme/small"'],
  ])("for %j sends %s", (allowedModels, sent) => {
    health.providers = [provider("acme", ["small"])];
    show({ allowedModels, requestedModels: allowedModels });
    expect(screen.queryByText(NO_ROUTE)).toBeNull();
    expect(screen.getByText(/chat\/completions/)).toHaveTextContent(
      `"model": ${sent}`,
    );
  });

  it("still says that no route matches a model that nobody serves", () => {
    health.providers = [provider("acme", ["small"])];
    show({ allowedModels: ["large"] });
    expect(screen.getByText(NO_ROUTE)).toBeInTheDocument();
  });
});

describe("routesForKey", () => {
  const route = (id) => {
    const [name, model] = id.split("/");
    return { id, provider: name, model, health: "healthy" };
  };
  const ROUTES = ["acme/small", "other/small", "acme/large"].map(route);
  const ids = (key) =>
    routesForKey(ROUTES, {
      allowedModels: [],
      allowedProviders: [],
      ...key,
    }).map(({ id, provider: by }) => `${id} by ${by}`);

  it("names no provider for a plain name that two of them serve", () => {
    expect(ids({ allowedModels: ["small"] })).toEqual(["small by undefined"]);
    expect(ids({ allowedModels: ["large"] })).toEqual(["large by acme"]);
  });

  it("suggests no plain name that can reach a provider the key may not use", () => {
    expect(
      ids({ allowedModels: ["small"], allowedProviders: ["acme"] }),
    ).toEqual([]);
    expect(
      ids({ allowedModels: ["large"], allowedProviders: ["acme"] }),
    ).toEqual(["large by acme"]);
  });

  it("keeps the full ids as they were", () => {
    expect(ids({})).toEqual([
      "acme/small by acme",
      "other/small by other",
      "acme/large by acme",
    ]);
    expect(ids({ allowedModels: ["other/small"] })).toEqual([
      "other/small by other",
    ]);
    expect(ids({ allowedModels: undefined })).toEqual([]);
  });
});
