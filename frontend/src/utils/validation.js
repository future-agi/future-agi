import { z } from "zod";

export const HtmlPromptValidationSchema = z
  .string({
    error: "This field is required",
  })
  .transform((str) =>
    str
      .replace(/<br\s*\/?>/gi, "\n")
      .replace(/<div\s*\/?>/gi, "\n")
      .replace(/<p\s*\/?>/gi, "\n")
      .replace(/<[^>]*>/g, "")
      .replace(/\n+/g, "\n")
      .trim(),
  );

export const getNumberValidation = (
  message = "This should be a valid number",
  options,
) => {
  const integerOnly =
    options?.integerOnly !== undefined ? options.integerOnly : false;

  const zeroAndPositive =
    options?.zeroAndPositive !== undefined ? options?.zeroAndPositive : false;
  const positive = options?.positive !== undefined ? options?.positive : false;

  let schema = z
    .number({
      error: message,
    })
    .or(
      z
        .string()
        .refine((str) => str.length >= 1 && !isNaN(Number(str)), message)
        .transform(Number),
    );

  if (integerOnly) {
    schema = schema.refine((num) => Number.isInteger(num), {
      message: "Value must be an integer (no decimal places)",
    });
  }

  if (positive) {
    schema = schema.refine((num) => num > 0, {
      message: "Value must be positive",
    });
  }

  if (zeroAndPositive) {
    schema = schema.refine((num) => num >= 0, {
      message: "Value must be positive or zero",
    });
  }

  return schema;
};
