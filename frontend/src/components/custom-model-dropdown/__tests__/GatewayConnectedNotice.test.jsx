/* eslint-disable react/prop-types */
// A provider connected in AI Gateway says so on its Settings card, and links
// to the page that manages that key. The card's own add, edit and delete stay
// about the key saved in Settings.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    develop: {
      apiKey: {
        create: "/model-hub/api-keys/",
        update: "/model-hub/api-keys/",
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/evaluations/decision-models", () => ({
  decisionModelsQueryKey: ["decision-models"],
}));

import KeyCard from "src/sections/develop-detail/Common/ConfigureKeys/KeyCard";
import CloudProviderCard from "../CloudProviderCard";
import { normalizeProviderStatus } from "../KeysHelper";

const status = (fields) =>
  normalizeProviderStatus({
    provider: "anthropic",
    display_name: "Anthropic",
    type: "text",
    has_key: false,
    masked_key: null,
    id: null,
    gateway_connected: false,
    key_source: "none",
    ...fields,
  });

const show = (card) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      {card}
    </QueryClientProvider>,
  );

const manageLink = () =>
  screen.queryByRole("link", { name: "Manage Anthropic in AI Gateway" });

describe("normalizeProviderStatus: AI Gateway fields", () => {
  it("keeps the gateway connection apart from hasKey", () => {
    const row = status({ gateway_connected: true, key_source: "gateway" });
    expect(row.gatewayConnected).toBe(true);
    expect(row.keySource).toBe("gateway");
    expect(row.hasKey).toBe(false);
    expect(row.id).toBeNull();
  });

  it("reads a server without the fields as not connected", () => {
    const row = normalizeProviderStatus({ provider: "openai", has_key: true });
    expect(row.gatewayConnected).toBe(false);
    expect(row.keySource).toBeNull();
  });
});

describe("KeyCard: connected via AI Gateway", () => {
  beforeEach(() => mocks.post.mockReset());

  it("shows the connection, a link to manage it, and still takes an own key", async () => {
    mocks.post.mockResolvedValue({ data: { result: {} } });
    const { container } = show(
      <KeyCard data={status({ gateway_connected: true })} />,
    );

    expect(screen.getByText("Connected via AI Gateway")).toBeInTheDocument();
    expect(manageLink()).toHaveAttribute(
      "href",
      "/dashboard/gateway/providers",
    );

    const input = container.querySelector("input");
    fireEvent.change(input, { target: { value: "own-key" } });
    fireEvent.click(screen.getByRole("button", { name: "save" }));
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/model-hub/api-keys/",
        expect.objectContaining({ provider: "anthropic", key: "own-key" }),
      ),
    );
  });

  it("says both when a key is saved here too", () => {
    show(
      <KeyCard
        data={status({
          has_key: true,
          masked_key: "sk-a****",
          id: "key-1",
          gateway_connected: true,
        })}
      />,
    );
    expect(
      screen.getByText("Also connected via AI Gateway"),
    ).toBeInTheDocument();
  });

  it("says nothing without a gateway key", () => {
    show(<KeyCard data={status({})} />);
    expect(screen.queryByTestId("gateway-connected-notice")).toBeNull();
    expect(manageLink()).toBeNull();
  });
});

describe("CloudProviderCard: connected via AI Gateway", () => {
  it("shows the connection beside its Add button", () => {
    show(
      <CloudProviderCard
        provider={status({ type: "json", gateway_connected: true })}
        showJsonField
        onDeleteClick={vi.fn()}
      />,
    );
    expect(screen.getByText("Connected via AI Gateway")).toBeInTheDocument();
    expect(manageLink()).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add" })).toBeEnabled();
  });
});
