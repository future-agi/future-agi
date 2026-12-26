import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import SecurityPackEnds from "../SecurityPackEnds";
import SingleSignOnNotice from "../SingleSignOnNotice";

const mockGet = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get: mockGet },
  endpoints: { auth: { ssoProviders: "/saml2_auth/idp-uploads/" } },
}));

const show = (what = <SingleSignOnNotice />) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      {what}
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
      "Single sign-on is on for your organization. It alone goes on until January 8, 2027 (UTC). After that day nobody can sign in with it any more",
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
      "If your organization uses single sign-on, it alone goes on until January 8, 2027 (UTC).",
    );
  });

  it("counts from the day on which the pack ends", async () => {
    mockGet.mockResolvedValue(providers({ is_enabled: true }));
    show(<SingleSignOnNotice removedOn="2027-01-01" />);

    expect(await screen.findByTestId("single-sign-on-ends")).toHaveTextContent(
      "until January 14, 2027 (UTC).",
    );
  });
});

describe("SecurityPackEnds", () => {
  const addon = {
    features: { included_features: ["saml_sso", "audit_logs", "custom_roles"] },
  };
  const after = "Unused time is prorated on your next invoice.";

  it.each([
    [
      "single sign-on in use goes on for some days",
      true,
      [],
      `Removing Security Pack turns off audit-log export and custom roles immediately. ${after}`,
    ],
    [
      "nobody signs in with it",
      false,
      [],
      `Removing Security Pack turns off SAML SSO, audit-log export and custom roles immediately. ${after}`,
    ],
    [
      "another pack gives custom roles",
      false,
      ["custom_roles"],
      `Removing Security Pack turns off SAML SSO and audit-log export immediately. Your organization keeps custom roles. ${after}`,
    ],
    [
      "the organization had all of it before",
      true,
      ["saml_sso", "audit_logs", "custom_roles"],
      `Your organization keeps SAML SSO, audit-log export and custom roles. ${after}`,
    ],
  ])("says what ends: %s", async (_name, isOn, staying, says) => {
    mockGet.mockReset().mockResolvedValue(providers({ is_enabled: isOn }));
    show(
      <p data-testid="ends">
        <SecurityPackEnds addon={addon} staying={staying} />
      </p>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("ends").textContent).toBe(says),
    );
  });
});
