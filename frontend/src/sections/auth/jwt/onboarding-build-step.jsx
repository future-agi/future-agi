import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { useForm, useWatch } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  Alert,
  Button,
  Head,
  LinkBtn,
  RHFChipGroup,
  RHFTextArea,
} from "src/sections/auth/signal/parts";
import {
  BUILDING_MAX_CHARS,
  NEEDED_BY_OPTIONS,
  STAGE_OPTIONS,
} from "./constants";
import { buildStepSchema } from "./zodSchema";

// A saved value outside the current options starts empty.
const known = (options, value) =>
  options.some((o) => o.value === value) ? value : "";

export default function OnboardingBuildStep({
  initialData,
  onSubmit,
  busy = false,
  onBack,
  serverError = null,
}) {
  const form = useForm({
    resolver: zodResolver(buildStepSchema),
    defaultValues: {
      building: initialData?.building || "",
      stage: known(STAGE_OPTIONS, initialData?.stage),
      needed_by: known(NEEDED_BY_OPTIONS, initialData?.needed_by),
    },
  });
  const [building, stage, neededBy] = useWatch({
    control: form.control,
    name: ["building", "stage", "needed_by"],
  });

  useEffect(() => {
    Object.entries(serverError?.fields || {}).forEach(([name, message]) =>
      form.setError(name, { type: "server", message }),
    );
  }, [serverError, form]);

  return (
    <>
      <Head title="What are you building?" sub="Tell us in a sentence or two" />
      {serverError?.message && <Alert>{serverError.message}</Alert>}
      <RHFTextArea
        control={form.control}
        name="building"
        label="What do you want to build or fix with Future AGI?"
        placeholder="e.g. A voice agent for insurance claims. I need to catch hallucinations before prod."
        hint="Required. One or two sentences is enough."
        rows={4}
        maxChars={BUILDING_MAX_CHARS}
      />
      <RHFChipGroup
        control={form.control}
        name="stage"
        label="Where is it today?"
        options={STAGE_OPTIONS}
      />
      <RHFChipGroup
        control={form.control}
        name="needed_by"
        label="When do you need it?"
        options={NEEDED_BY_OPTIONS}
      />
      <Button
        busy={busy}
        busyLabel="Saving"
        disabled={!building?.trim() || !stage || !neededBy}
        onClick={form.handleSubmit((values) => onSubmit(values))}
      >
        Continue
      </Button>
      <p className="sg-foot sg-center">
        <LinkBtn disabled={busy} onClick={onBack}>
          Back
        </LinkBtn>
      </p>
    </>
  );
}

OnboardingBuildStep.propTypes = {
  initialData: PropTypes.shape({
    building: PropTypes.string,
    stage: PropTypes.string,
    needed_by: PropTypes.string,
  }),
  onSubmit: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
  serverError: PropTypes.shape({
    fields: PropTypes.objectOf(PropTypes.string),
    message: PropTypes.string,
  }),
};
