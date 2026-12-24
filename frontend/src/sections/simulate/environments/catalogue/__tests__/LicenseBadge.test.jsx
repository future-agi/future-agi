import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import CatalogueCard from "../CatalogueCard";
import LicenseBadge, {
  formatBackedTaskCount,
  isCommerciallyCleanHosted,
} from "../LicenseBadge";

describe("LicenseBadge & backed count formatting", () => {
  it("renders green Commercially Clean Hosted badge for hostable commercial SPDX", () => {
    render(
      <LicenseBadge
        spdx="CC-BY-4.0"
        commercialUse
        attribution="Google FLEURS dataset contributors (CC BY 4.0)."
      />,
    );

    const badge = screen.getByTestId("license-badge");
    expect(badge.getAttribute("data-license-tier")).toBe("hosted");
    expect(badge.getAttribute("data-license-spdx")).toBe("CC-BY-4.0");
    expect(screen.getByText("Commercially Clean Hosted")).toBeTruthy();
    expect(screen.getByTestId("license-spdx").textContent).toBe("CC-BY-4.0");
  });

  it("renders amber BYO Required badge for CC-BY-NC-4.0 and UNVERIFIED even if commercialUse is true", () => {
    const { rerender } = render(
      <LicenseBadge
        spdx="CC-BY-NC-4.0"
        commercialUse
        attribution="CognitiveLab Nayana OCR (CC BY-NC 4.0)."
      />,
    );

    let badge = screen.getByTestId("license-badge");
    expect(badge.getAttribute("data-license-tier")).toBe("byo");
    expect(screen.getByText("BYO Required")).toBeTruthy();
    expect(screen.getByTestId("license-spdx").textContent).toBe("CC-BY-NC-4.0");

    rerender(<LicenseBadge spdx="UNVERIFIED" commercialUse={false} />);
    badge = screen.getByTestId("license-badge");
    expect(badge.getAttribute("data-license-tier")).toBe("byo");
    expect(screen.getByTestId("license-spdx").textContent).toBe("UNVERIFIED");
  });

  it("renders null when spdx is missing", () => {
    const { container } = render(<LicenseBadge spdx="" commercialUse />);
    expect(container.firstChild).toBeNull();
  });

  it("enforces HOSTABLE_CORPUS_LICENSES in isCommerciallyCleanHosted", () => {
    expect(
      isCommerciallyCleanHosted({ spdx: "Apache-2.0", commercialUse: true }),
    ).toBe(true);
    expect(
      isCommerciallyCleanHosted({ spdx: "CC-BY-SA-4.0", commercialUse: true }),
    ).toBe(true);
    expect(
      isCommerciallyCleanHosted({ spdx: "CC-BY-NC-4.0", commercialUse: true }),
    ).toBe(false);
    expect(
      isCommerciallyCleanHosted({ spdx: "Apache-2.0", commercialUse: false }),
    ).toBe(false);
    expect(
      isCommerciallyCleanHosted({ spdx: "Apache-2.0", commercialUse: null }),
    ).toBe(false);
    expect(
      isCommerciallyCleanHosted({ spdx: "Apache-2.0", commercialUse: undefined }),
    ).toBe(false);
    expect(
      isCommerciallyCleanHosted({ spdx: "Apache-2.0", commercialUse: "true" }),
    ).toBe(false);
  });

  it("formats backed counts as 'N of M upstream' when backed < upstream", () => {
    expect(formatBackedTaskCount(2000, 86366)).toBe("2,000 of 86,366 upstream");
    expect(formatBackedTaskCount(50, 50)).toBe("50 tasks");
    expect(formatBackedTaskCount(1, 1)).toBe("1 task");
    expect(formatBackedTaskCount(null, 50)).toBeNull();
  });

  it("renders LicenseBadge and exact 'N of M upstream' count inside CatalogueCard", () => {
    render(
      <ul>
        <CatalogueCard
          entry={{
            entry_key: "release:street-geo",
            name: "Street Geolocation",
            tagline: "Multi-tool street-level geolocation.",
            source_kind: "futureagi",
            source_label: "Future AGI",
            support_status: "ready_to_run",
            support_label: "Ready to run",
            can_run: true,
            tasks_count: 2000,
            backed_task_count: 2000,
            upstream_total_tasks: 86366,
            splits: ["train", "test"],
            rl_access_label: "RL ready",
            license_spdx: "CC-BY-SA-4.0",
            commercial_use: true,
            attribution: "Mapillary contributors (CC BY-SA 4.0).",
          }}
          onOpen={vi.fn()}
          onRequestInterest={vi.fn()}
        />
      </ul>,
    );

    expect(screen.getByTestId("license-badge").getAttribute("data-license-tier")).toBe(
      "hosted",
    );
    expect(screen.getByText("Commercially Clean Hosted")).toBeTruthy();
    expect(screen.getByText(/2,000 of 86,366 upstream/)).toBeTruthy();
  });
});
