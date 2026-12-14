import { beforeEach, describe, expect, it, vi } from "vitest";

const { axios, CLAIM_PATH } = vi.hoisted(() => ({
  axios: { post: vi.fn() },
  CLAIM_PATH: "/accounts/aws-marketplace/launch-claim/",
}));

vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: { auth: { awsLaunchClaim: CLAIM_PATH } },
}));

import {
  AWS_LINK_CODE_STORAGE_KEY,
  captureAwsMarketplaceLinkCode,
  claimPendingAwsMarketplaceLink,
  hasPendingAwsMarketplaceLink,
} from "./aws-marketplace-link";

describe("AWS Marketplace link code", () => {
  beforeEach(() => {
    sessionStorage.clear();
    axios.post.mockReset();
    window.history.replaceState(null, "", "/");
  });

  it("moves the code out of the address bar into sessionStorage", () => {
    window.history.replaceState(
      null,
      "",
      "/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop&aws_link_code=synthetic-code",
    );

    expect(captureAwsMarketplaceLinkCode()).toBe(true);

    expect(window.location.pathname).toBe("/auth/jwt/login");
    expect(window.location.search).toBe("?returnTo=%2Fdashboard%2Fdevelop");
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBe(
      "synthetic-code",
    );
  });

  it("moves a code in the fragment out of the address bar", () => {
    window.history.replaceState(
      null,
      "",
      "/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop#aws_link_code=synthetic-code",
    );
    expect(hasPendingAwsMarketplaceLink()).toBe(false);

    expect(captureAwsMarketplaceLinkCode()).toBe(true);

    expect(window.location.pathname).toBe("/auth/jwt/login");
    expect(window.location.search).toBe("?returnTo=%2Fdashboard%2Fdevelop");
    expect(window.location.hash).toBe("");
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBe(
      "synthetic-code",
    );
    expect(hasPendingAwsMarketplaceLink()).toBe(true);
  });

  it("does nothing when the address has no code", () => {
    window.history.replaceState(null, "", "/auth/jwt/login?returnTo=%2F");

    expect(captureAwsMarketplaceLinkCode()).toBe(false);

    expect(window.location.search).toBe("?returnTo=%2F");
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBeNull();
  });

  it("claims the code once after sign-in and forgets it", async () => {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, "synthetic-code");
    axios.post.mockResolvedValue({ status: 200 });

    await expect(claimPendingAwsMarketplaceLink()).resolves.toBe("linked");
    await expect(claimPendingAwsMarketplaceLink()).resolves.toBeNull();

    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(CLAIM_PATH, {
      code: "synthetic-code",
    });
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBeNull();
  });

  it("reports a refused claim and does not retry it", async () => {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, "synthetic-code");
    axios.post.mockRejectedValue({ status: 400 });

    await expect(claimPendingAwsMarketplaceLink()).resolves.toBe("refused");
    await expect(claimPendingAwsMarketplaceLink()).resolves.toBeNull();

    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("never reads access or refresh tokens from the address", async () => {
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop?access_token=a&refresh_token=b",
    );

    expect(captureAwsMarketplaceLinkCode()).toBe(false);
    await expect(claimPendingAwsMarketplaceLink()).resolves.toBeNull();

    expect(axios.post).not.toHaveBeenCalled();
  });
});
