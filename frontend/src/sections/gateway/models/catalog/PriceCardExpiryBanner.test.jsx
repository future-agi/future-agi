import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import PriceCardExpiryBanner, {
  priceCardWarnings,
} from "./PriceCardExpiryBanner";

const fresh = {
  provider: "anthropic-direct",
  as_of: "2026-12-10",
  days_until_stale: 86,
  near_stale: false,
  stale: false,
};
const near = {
  provider: "anthropic-direct",
  as_of: "2026-12-10",
  days_until_stale: 10,
  near_stale: true,
  stale: false,
};
const stale = {
  provider: "acme-direct",
  as_of: "2026-09-01",
  days_until_stale: -2,
  near_stale: true,
  stale: true,
};

describe("PriceCardExpiryBanner", () => {
  it("renders nothing while every card is fresh or the field is absent", () => {
    const { container, rerender } = render(
      <PriceCardExpiryBanner expiry={[fresh]} />,
    );
    expect(container).toBeEmptyDOMElement();
    rerender(<PriceCardExpiryBanner expiry={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("warns 14 days ahead, naming the provider, its date and the days left", () => {
    render(<PriceCardExpiryBanner expiry={[fresh, near]} />);
    const banners = screen.getAllByTestId("price-card-expiry-banner");
    expect(banners).toHaveLength(1);
    expect(banners[0]).toHaveTextContent("anthropic-direct");
    expect(banners[0]).toHaveTextContent("2026-12-10");
    expect(banners[0]).toHaveTextContent("in 10 days");
  });

  it("shows an error banner for a stale card", () => {
    render(<PriceCardExpiryBanner expiry={[near, stale]} />);
    const banners = screen.getAllByTestId("price-card-expiry-banner");
    expect(banners).toHaveLength(2);
    expect(banners[1]).toHaveTextContent("acme-direct");
    expect(banners[1]).toHaveTextContent("2026-09-01");
    expect(banners[1]).toHaveTextContent("is stale");
  });

  it("maps severity: warning when near stale, error when stale", () => {
    expect(priceCardWarnings([near, stale]).map((w) => w.severity)).toEqual([
      "warning",
      "error",
    ]);
    expect(priceCardWarnings(null)).toEqual([]);
  });
});
