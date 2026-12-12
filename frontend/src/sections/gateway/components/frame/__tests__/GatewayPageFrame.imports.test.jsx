import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import { GatewayStatusChip } from "..";

// Many gateway tests mock notistack with enqueueSnackbar alone and use a
// frame part such as a status chip without the organization context. The
// frame loads the admin notice, and so the organization context and its
// snackbar provider, only on a page that shows it.
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("Frame parts without the organization context", () => {
  it("render a status chip with notistack mocked to enqueueSnackbar", () => {
    render(<GatewayStatusChip tone="healthy" label="Healthy" />);
    expect(screen.getByText("Healthy")).toBeInTheDocument();
  });
});
