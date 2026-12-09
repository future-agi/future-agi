import type { ComponentType, ReactElement, ReactNode } from "react";
import { ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltipJs from "src/components/tooltip";
import {
  unfinishedAriaLabel,
  unfinishedReasonMeta,
  unfinishedTooltipLines,
  type UnfinishedSummary,
} from "./unfinishedCalls";

const CustomTooltip = CustomTooltipJs as unknown as ComponentType<{
  show: boolean;
  arrow?: boolean;
  describeChild?: boolean;
  placement?: "top" | "bottom" | "left" | "right";
  size?: string;
  title: ReactNode;
  children: ReactElement;
}>;

const MAX_REASON_ICONS = 2;

export interface UnfinishedCallsFlagProps {
  unfinished?: UnfinishedSummary | null;
  onOpen?: () => void;
}

export default function UnfinishedCallsFlag({
  unfinished,
  onOpen,
}: UnfinishedCallsFlagProps) {
  if (!unfinished?.count) return null;

  const reasons = unfinished.reasons ?? [];
  const visibleReasons = reasons.slice(0, MAX_REASON_ICONS);
  const overflow = Math.max(reasons.length - MAX_REASON_ICONS, 0);
  const lines = unfinishedTooltipLines(unfinished);
  const ariaLabel = unfinishedAriaLabel(unfinished);

  return (
    <CustomTooltip
      show
      arrow
      describeChild
      placement="top"
      size="small"
      title={
        <Stack spacing={0.25}>
          {lines.map((line, index) => (
            <Typography
              key={index}
              sx={{
                typography: "s3",
                color: "inherit",
                ...(index === 0 && { fontWeight: 600 }),
                ...(index === lines.length - 1 && { pt: 0.5 }),
              }}
            >
              {line}
            </Typography>
          ))}
        </Stack>
      }
    >
      <ButtonBase
        type="button"
        aria-label={ariaLabel}
        onClick={(event) => {
          event.stopPropagation();
          onOpen?.();
        }}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          px: 0.5,
          py: 0.25,
          borderRadius: 0.5,
          flexShrink: 0,
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 1,
          },
        }}
      >
        <Iconify
          icon="solar:danger-triangle-linear"
          width={14}
          sx={{ color: "status.warning.fg", flexShrink: 0 }}
        />
        <Typography
          component="span"
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "status.warning.fg",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {unfinished.count}
        </Typography>
        {visibleReasons.map((item) => (
          <Iconify
            key={item.reason}
            icon={unfinishedReasonMeta(item.reason).icon}
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        ))}
        {overflow > 0 && (
          <Typography
            component="span"
            sx={{
              typography: "s3",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`+${overflow}`}
          </Typography>
        )}
      </ButtonBase>
    </CustomTooltip>
  );
}
