import React from "react";
import { expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useTestEmailAlert } from "./useEmailAlerts";

// A test shows whether the certificate can be verified and whether the server confirms
// an email. Both stand in the list of the alerts.
it("reads the alerts again after a test email", async () => {
  vi.spyOn(axios, "post").mockResolvedValue({ data: { status: true } });
  const client = new QueryClient();
  const again = vi.spyOn(client, "invalidateQueries");
  const { result } = renderHook(() => useTestEmailAlert(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await act(() => result.current.mutateAsync({ id: "a1" }));
  expect(again).toHaveBeenCalledWith({
    queryKey: ["agentcc", "email-alerts"],
  });
});
