import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ManagedRefusalAlert from "./ManagedRefusalAlert";

const refusal = {
  title: "Credit exhausted",
  body: "Add credits to continue.",
};

describe("ManagedRefusalAlert r5g2", () => {
  it("does not prefix the sentence with the HTTP status", () => {
    render(<ManagedRefusalAlert refusal={refusal} status={402} />);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Add credits to continue.");
    expect(alert).not.toHaveTextContent(/HTTP|402/);
  });
});
