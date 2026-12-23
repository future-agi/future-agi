import React from "react";
import { FormProvider, useForm } from "react-hook-form";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

import PersonaAddCustomProperties from "../PersonaCreateEdit/PersonaAddCustomProperties";
import {
  getPersonaDefaultValues,
  PersonCreateValidationSchema,
} from "../PersonaCreateEdit/common";

const basePersona = {
  simulationType: "text",
  multilingual: false,
  language: "en",
  name: "Caller",
  description: "A patient caller",
  gender: [],
  ageGroup: [],
  location: ["India"],
  profession: [],
  personality: [{ value: "Friendly and cooperative" }],
  communicationStyle: ["Direct and concise"],
  accent: [],
  conversationSpeed: [],
  backgroundSound: null,
  finishedSpeakingSensitivity: 1,
  interruptSensitivity: 1,
  customProperties: [],
  additionalInstruction: null,
  tone: "",
  verbosity: "",
  punctuation: "",
  typosFrequency: "",
  slangUsage: "",
  regionalMix: "",
  emojiUsage: "",
};

function Harness() {
  const form = useForm({
    defaultValues: {
      customProperties: [],
    },
  });
  return (
    <FormProvider {...form}>
      <PersonaAddCustomProperties />
    </FormProvider>
  );
}

describe("Persona custom properties multi-value support", () => {
  it("keeps a single value as a string and preserves multiple values as an array", () => {
    const result = PersonCreateValidationSchema.safeParse({
      ...basePersona,
      customProperties: [
        { key: "tier", values: ["enterprise"] },
        { key: "interests", values: ["music", "sports"] },
      ],
    });

    expect(result.success).toBe(true);
    expect(result.data.customProperties).toEqual({
      tier: "enterprise",
      interests: ["music", "sports"],
    });
  });

  it("merges duplicate property keys instead of overwriting earlier values", () => {
    const result = PersonCreateValidationSchema.safeParse({
      ...basePersona,
      customProperties: [
        { key: "interests", value: "music" },
        { key: "interests", value: "sports" },
      ],
    });

    expect(result.success).toBe(true);
    expect(result.data.customProperties).toEqual({
      interests: ["music", "sports"],
    });
  });

  it("hydrates both string and array customProperties in getPersonaDefaultValues", () => {
    const defaults = getPersonaDefaultValues({
      name: "Caller",
      description: "Desc",
      simulationType: "text",
      metadata: {
        tier: "enterprise",
        interests: ["music", "sports"],
      },
    });

    expect(
      defaults.customProperties.map(({ key, values }) => ({ key, values })),
    ).toEqual([
      { key: "tier", values: ["enterprise"] },
      { key: "interests", values: ["music", "sports"] },
    ]);
  });

  it("allows adding and removing multiple values for a custom-created property", () => {
    render(<Harness />);

    fireEvent.click(screen.getByText("Add custom properties"));
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(screen.getAllByPlaceholderText("Enter value")).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Add value" }));
    expect(screen.getAllByPlaceholderText("Enter value")).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "Remove value 2" }));
    expect(screen.getAllByPlaceholderText("Enter value")).toHaveLength(1);
  });
});
