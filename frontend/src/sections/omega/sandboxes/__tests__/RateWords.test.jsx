import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import SandboxRateBadge from "../components/SandboxRateBadge";
import { renderSandboxes, sandboxView } from "./helpers";

describe("the price of a sandbox", () => {
  it.each(["create", "fleet"])(
    "%s says in words that a failure of ours costs nothing",
    (variant) => {
      renderSandboxes(
        <SandboxRateBadge variant={variant} sandboxes={[sandboxView()]} />,
      );
      expect(
        screen.getByText("No charge if our system fails"),
      ).toBeInTheDocument();
      expect(document.body.textContent).not.toContain("failed_infra");
    },
  );
});
