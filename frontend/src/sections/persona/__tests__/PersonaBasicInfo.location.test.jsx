import React from "react";
import { describe, expect, it } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { render, screen } from "src/utils/test-utils";

import PersonaBasicInfo from "../PersonaCreateEdit/PersonaBasicInfo";
import {
  getPersonaDefaultValues,
  PersonCreateValidationSchema,
} from "../PersonaCreateEdit/common";

// The required behavioural settings of a voice persona, filled in so that
// Location is the only field these tests leave empty.
const behaviouralSettings = {
  personality: [{ value: "Friendly and cooperative" }],
  communicationStyle: ["Direct and concise"],
  accent: ["american"],
};

// Values the create persona form submits once Name, Description, Language and
// the behavioural settings are filled in. Location is left at its empty
// default unless overridden.
const formValues = (overrides = {}) => ({
  ...getPersonaDefaultValues(),
  simulationType: "voice",
  name: "angry_customer",
  description: "A customer who is angry about the product",
  language: "english",
  ...behaviouralSettings,
  ...overrides,
});

describe("Persona create/edit form: Location", () => {
  it("rejects an empty Location with a field error", () => {
    const result = PersonCreateValidationSchema.safeParse(formValues());

    expect(result.success).toBe(false);
    expect(result.error.flatten().fieldErrors.location).toEqual([
      "Location is required",
    ]);
  });

  it("rejects an empty Location for a multilingual persona", () => {
    const result = PersonCreateValidationSchema.safeParse(
      formValues({ multilingual: true, language: ["english"] }),
    );

    expect(result.success).toBe(false);
    expect(result.error.flatten().fieldErrors.location).toEqual([
      "Location is required",
    ]);
  });

  it("still accepts a persona with a Location selected", () => {
    const result = PersonCreateValidationSchema.safeParse(
      formValues({ location: ["India"] }),
    );

    expect(result.success).toBe(true);
    expect(result.data.location).toEqual(["India"]);
  });

  it("blocks edit-save of a persona with no Location until one is set", () => {
    const values = getPersonaDefaultValues({
      name: "angry_customer",
      description: "A customer who is angry about the product",
      location: null,
      languages: ["english"],
      multilingual: false,
      simulationType: "voice",
      personality: [],
      conversationSpeed: [],
    });

    const blocked = PersonCreateValidationSchema.safeParse(values);
    expect(blocked.success).toBe(false);
    expect(blocked.error.flatten().fieldErrors.location).toEqual([
      "Location is required",
    ]);

    const saved = PersonCreateValidationSchema.safeParse({
      ...values,
      ...behaviouralSettings,
      location: ["Canada"],
    });
    expect(saved.success).toBe(true);
    expect(saved.data.location).toEqual(["Canada"]);
  });

  it("marks the Location field as required", () => {
    const BasicInfoForm = () => {
      const form = useForm({ defaultValues: getPersonaDefaultValues() });
      return (
        <FormProvider {...form}>
          <PersonaBasicInfo />
        </FormProvider>
      );
    };

    render(<BasicInfoForm />);

    expect(screen.getByLabelText(/^Location/)).toBeRequired();
  });
});
