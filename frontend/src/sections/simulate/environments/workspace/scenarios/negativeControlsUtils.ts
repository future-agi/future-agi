import type {
  HarnessControlStepApi,
  HarnessNegativeControlApi,
} from "src/generated/api-contracts/api.schemas";

export const CONTROL_SLUG_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/;

export interface EditableNegativeControl {
  name: string;
  why: string;
  steps: Array<{
    tool: string;
    arguments: Record<string, string>;
  }>;
  must_fail: string[];
}

export function isNegativeControlInvalid(
  control: EditableNegativeControl,
): boolean {
  const trimmedName = control.name.trim();
  if (!trimmedName || !CONTROL_SLUG_PATTERN.test(trimmedName)) {
    return true;
  }
  if (
    control.steps.length > 0 &&
    !control.steps.some((step) => step.tool.trim().length > 0)
  ) {
    return true;
  }
  return false;
}

export function hasInvalidNegativeControls(
  controls: readonly EditableNegativeControl[],
): boolean {
  return controls.some(isNegativeControlInvalid);
}

export function normaliseNegativeControls(
  controls: readonly HarnessNegativeControlApi[] | undefined | null,
): EditableNegativeControl[] {
  if (!Array.isArray(controls)) return [];
  return controls.map((control) => {
    const rawSteps: readonly HarnessControlStepApi[] = Array.isArray(
      control.steps,
    )
      ? control.steps
      : [];
    const steps = rawSteps.map((step) => ({
      tool: step.tool ?? "",
      arguments:
        step.arguments && typeof step.arguments === "object"
          ? { ...step.arguments }
          : {},
    }));
    return {
      name: control.name ?? "",
      why: control.why ?? "",
      steps,
      must_fail: Array.isArray(control.must_fail) ? [...control.must_fail] : [],
    };
  });
}

export function serializeNegativeControls(
  controls: readonly EditableNegativeControl[],
): EditableNegativeControl[] {
  return controls.map((control) => ({
    name: control.name.trim(),
    why: control.why.trim(),
    steps: control.steps
      .map((step) => ({
        tool: step.tool.trim(),
        arguments: step.arguments ?? {},
      }))
      .filter((step) => step.tool.length > 0),
    must_fail: control.must_fail,
  }));
}
