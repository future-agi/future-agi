import React, { useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { useQuery } from "@tanstack/react-query";
import CustomModelOptions from "src/components/custom-model-options/CustomModelOptions";
import axios, { endpoints } from "src/utils/axios";
import {
  getModelParamValues,
  transformModelParams,
} from "src/sections/workbench/createPrompt/Playground/common";
import {
  normalizeConfigurationForLoad,
  normalizeConfigurationForSave,
} from "src/sections/workbench/createPrompt/common";
import {
  JUDGE_NUMERIC_PARAM_KEYS,
  pickJudgeModelParams,
} from "../utils/judgeModelParams";

/**
 * Judge-model numeric parameter popover (temperature, max_tokens) for eval config.
 *
 * Thinking / reasoning_effort is surfaced inline beside ModelSelector via
 * ThinkingLevelPill; applying slider changes here preserves any active
 * `value.reasoning_effort` so the two controls stay cleanly in sync.
 */
export default function EvalModelParams({
  model,
  value,
  onChange,
  disabled = false,
}) {
  const {
    control,
    getValues,
    setValue,
    reset,
    formState: { isDirty },
  } = useForm();

  const { data, isError } = useQuery({
    queryKey: ["eval-model-params-defs", model],
    queryFn: () =>
      axios.get(endpoints.develop.modelParams, {
        params: { model, provider: "default", model_type: "llm" },
      }),
    enabled: Boolean(model),
    staleTime: 60000,
  });

  const transformed = useMemo(() => {
    if (!data?.data?.result) return null;
    const { sliders = [] } = data.data.result;
    return transformModelParams({
      sliders: sliders.filter((slider) =>
        JUDGE_NUMERIC_PARAM_KEYS.includes(slider?.label),
      ),
    });
  }, [data]);

  const seeded = useMemo(
    () =>
      getModelParamValues(
        transformed || {},
        normalizeConfigurationForLoad(value || {}) || {},
      ),
    [transformed, value],
  );

  useEffect(() => {
    reset({ config: seeded });
  }, [seeded, reset]);

  const handleApply = () => {
    const config = normalizeConfigurationForSave(getValues("config")) || {};
    onChange(
      pickJudgeModelParams({
        ...config,
        ...(value?.reasoning_effort
          ? { reasoning_effort: value.reasoning_effort }
          : {}),
      }),
    );
  };

  return (
    <CustomModelOptions
      isModalContainer
      control={control}
      handleApply={handleApply}
      reset={reset}
      setValue={setValue}
      responseSchema={[]}
      modelConfig={seeded}
      isDirty={isDirty}
      disabledHover
      disabledClick={disabled || isError || !transformed}
      modelParams={transformed}
    />
  );
}

EvalModelParams.propTypes = {
  model: PropTypes.string,
  value: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
