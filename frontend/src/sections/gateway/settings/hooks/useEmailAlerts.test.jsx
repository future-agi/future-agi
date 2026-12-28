import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useTestEmailAlert, useUpdateEmailAlert } from "./useEmailAlerts";

const hookWithClient = (hook) => {
  const client = new QueryClient();
  const again = vi.spyOn(client, "invalidateQueries");
  const { result } = renderHook(hook, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  return { result, again };
};
const LIST = { queryKey: ["agentcc", "email-alerts"] };

afterEach(() => vi.restoreAllMocks());

// A test shows whether the certificate can be verified and whether the server confirms
// an email. Both stand in the list of the alerts.
it("reads the alerts again after a test email", async () => {
  vi.spyOn(axios, "post").mockResolvedValue({ data: { status: true } });
  const { result, again } = hookWithClient(() => useTestEmailAlert());
  await act(() => result.current.mutateAsync({ id: "a1" }));
  expect(again).toHaveBeenCalledWith(LIST);
});

// A save is refused when somebody else moved the alert to another server. Who opens it
// again has to see that server.
it.each([
  ["saved", () => Promise.resolve({ data: { status: true } })],
  ["refused", () => Promise.reject(new Error("moved"))],
])("reads the alerts again after an edit that was %s", async (_, answer) => {
  vi.spyOn(axios, "patch").mockImplementation(answer);
  const { result, again } = hookWithClient(() => useUpdateEmailAlert());
  await act(() =>
    result.current.mutateAsync({ id: "a1", name: "n" }).catch(() => {}),
  );
  expect(again).toHaveBeenCalledWith(LIST);
});
