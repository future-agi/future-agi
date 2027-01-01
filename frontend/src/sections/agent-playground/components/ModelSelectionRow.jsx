import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Divider, IconButton, Typography, Tooltip } from "@mui/material";
import { useFormContext, Controller } from "react-hook-form";
import CustomModelDropdown from "src/components/custom-model-dropdown/CustomModelDropdown";
import {
  ThinkingLevelPill,
  resolveModelReasoningCapabilities,
} from "src/components/model-picker";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";

export default function ModelSelectionRow({
  modelConfig,
  isModelSelected,
  onModelChange,
  onParamsClick,
  disabled,
  reasoningEffort = null,
  reasoningLevels,
  onReasoningEffortChange,
}) {
  const { control, formState } = useFormContext();
  const [openSelectModel, setOpenSelectModel] = useState(false);
  const modelContainerRef = useRef(null);
  const modelError = formState.errors?.modelConfig?.model;

  const reasoningCaps = useMemo(
    () =>
      resolveModelReasoningCapabilities(
        modelConfig?.modelDetail?.model_name
          ? modelConfig.modelDetail
          : modelConfig?.model,
        { explicitLevels: reasoningLevels },
      ),
    [modelConfig?.model, modelConfig?.modelDetail, reasoningLevels],
  );

  return (
    <Box display="flex" flexDirection="column" sx={{ width: "100%" }}>
      <Box display="flex" sx={{ alignItems: "center", gap: 0.75 }}>
        <Box
          display="flex"
          flexDirection="row"
          borderRadius="4px"
          gap={1}
          ref={modelContainerRef}
          sx={{
            border: "1px solid",
            borderColor: modelError ? "error.main" : "divider",
            height: "32px",
            display: "flex",
            alignItems: "center",
            flex: 1,
            minWidth: 0,
            borderRadius: (theme) =>
              openSelectModel
                ? theme.spacing(0.5, 0.5, 0, 0)
                : theme.spacing(0.5),
          }}
        >
          <Controller
            name="modelConfig"
            control={control}
            render={({ field }) => {
              const currentModel = field.value?.model || modelConfig?.model;
              const currentModelDetail =
                field.value?.modelDetail || modelConfig?.modelDetail;

              return (
                <CustomModelDropdown
                  isModalContainer
                  openSelectModel={openSelectModel}
                  setOpenSelectModel={setOpenSelectModel}
                  hoverPlacement="bottom-start"
                  buttonTitle="Select Model"
                  buttonIcon={
                    <Iconify
                      icon="solar:graph-linear"
                      width={14}
                      sx={{ cursor: "pointer", color: "text.primary" }}
                    />
                  }
                  value={currentModel}
                  modelDetail={currentModelDetail}
                  onChange={(e) => {
                    const value = e.target.value;
                    field.onChange({
                      ...field.value,
                      model: value.model_name,
                      modelDetail: value,
                      maxTokens: 1000,
                    });
                    onModelChange?.(e);
                  }}
                  modelContainerRef={modelContainerRef}
                  extraParams={{ model_type: "llm" }}
                />
              );
            }}
          />
          <Divider
            orientation="vertical"
            flexItem
            sx={{
              height: "20px",
              borderColor: "divider",
              marginBottom: 1,
              marginTop: "4px",
            }}
          />
          <Tooltip
            title={!isModelSelected ? "Select model first" : ""}
            placement="top"
            arrow
          >
            <span>
              <IconButton
                size="small"
                sx={{
                  pr: 1,
                  opacity: isModelSelected ? 1 : 0.5,
                  "&:disabled": {
                    cursor: "not-allowed",
                    pointerEvents: "auto",
                  },
                }}
                disabled={!isModelSelected || disabled}
                onClick={onParamsClick}
              >
                <SvgColor
                  src="/assets/prompt/slider-options.svg"
                  sx={{
                    height: "14px",
                    width: "14px",
                    bgcolor: "text.primary",
                  }}
                />
              </IconButton>
            </span>
          </Tooltip>
        </Box>

        {isModelSelected && onReasoningEffortChange && (
          <ThinkingLevelPill
            compact
            value={reasoningEffort}
            onChange={onReasoningEffortChange}
            levels={reasoningCaps.levels}
            supportsReasoning={reasoningCaps.supportsReasoning}
            modelName={modelConfig?.model || ""}
            disabled={disabled}
            testId="agent-node-thinking-level-pill"
          />
        )}
      </Box>
      {modelError && (
        <Typography
          variant="caption"
          sx={{
            color: "error.main",
            mt: 0.5,
            ml: 1,
          }}
        >
          {modelError.message}
        </Typography>
      )}
    </Box>
  );
}

ModelSelectionRow.propTypes = {
  modelConfig: PropTypes.shape({
    model: PropTypes.string,
    modelDetail: PropTypes.object,
  }),
  isModelSelected: PropTypes.bool.isRequired,
  onModelChange: PropTypes.func.isRequired,
  onParamsClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  reasoningEffort: PropTypes.string,
  reasoningLevels: PropTypes.arrayOf(PropTypes.string),
  onReasoningEffortChange: PropTypes.func,
};
