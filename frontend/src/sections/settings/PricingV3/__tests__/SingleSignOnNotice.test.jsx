import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import SingleSignOnNotice from "../SingleSignOnNotice";

const mockGet = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get: mockGet },
  endpoints: { auth: { ssoProviders: "/saml2_auth/idp-uploads/" } },
}));

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SingleSignOnNotice />
    </QueryClientProvider>,
  );
const providers = (...results) => ({ data: { result: { results } } });

describe("SingleSignOnNotice", () => {
  beforeEach(() => {
    mockGet.mockReset();
    vi.spyOn(Date, "now").mockReturnValue(Date.UTC(2026, 11, 26, 23, 30));
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("names the last day of single sign-on", async () => {
    mockGet.mockResolvedValue(providers({ is_enabled: true }));
    show();

    const notice = await screen.findByTestId("single-sign-on-ends");
    expect(notice).toHaveTextContent(
      "Single sign-on is on for your organization. It alone goes on until January 8, 2027. After that day nobody can sign in with it any more",
    );
    expect(
      screen.getByRole("link", { name: "support@futureagi.com" }),
    ).toHaveAttribute("href", "mailto:support@futureagi.com");
  });

  it.each([
    ["no provider", []],
    ["a provider that is off", [{ is_enabled: false }]],
  ])("says nothing with %s", async (_name, results) => {
    mockGet.mockResolvedValue(providers(...results));
    show();

    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    await new Promise((done) => setTimeout(done, 20));
    expect(screen.queryByTestId("single-sign-on-ends")).not.toBeInTheDocument();
  });

  it("names the case when it cannot be read", async () => {
    mockGet.mockRejectedValue({ statusCode: 500 });
    show();

    expect(await screen.findByTestId("single-sign-on-ends")).toHaveTextContent(
      "If your organization uses single sign-on, it alone goes on until January 8, 2027.",
    );
  });
});
