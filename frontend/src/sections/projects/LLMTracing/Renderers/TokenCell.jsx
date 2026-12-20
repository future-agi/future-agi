import React from "react";
import ObservedUsageValue from "./ObservedUsageValue";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

const compactCount = new Intl.NumberFormat(undefined, {
  notation: "compact",
  maximumFractionDigits: 1,
});
const cellCount = (value) => compactCount.format(value).toLocaleLowerCase();

const BreakdownTooltip = ({ promptTokens, completionTokens, totalTokens }) => (
  <Box sx={{ p: 0.5, minWidth: 160 }}>
    <Typography sx={{ fontSize: 12, fontWeight: 600, mb: 1 }}>
      Usage breakdown
    </Typography>
    <BRow
      label="Input usage"
      value={promptTokens}
      icon="solar:arrow-down-linear"
      bold
    />
    <BRow label="input" value={promptTokens} />
    <Box sx={{ my: 0.75 }} />
    <BRow
      label="Output usage"
      value={completionTokens}
      icon="solar:arrow-up-linear"
      bold
    />
    <BRow label="output" value={completionTokens} />
    <Box sx={{ borderTop: "1px solid rgba(255,255,255,0.15)", my: 0.75 }} />
    <BRow label="Total usage" value={totalTokens} bold />
  </Box>
);

const BRow = ({ label, value, icon, bold }) => (
  <Box
    sx={{
      display: "flex",
      justifyContent: "space-between",
      alignItems: "center",
      py: 0.1,
      pl: bold ? 0 : 1.5,
      gap: 2,
    }}
  >
    <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
      <Typography
        sx={{
          fontSize: 12,
          fontWeight: bold ? 600 : 400,
          color: bold ? "inherit" : "text.secondary",
        }}
      >
        {label}
      </Typography>
      {icon && <Iconify icon={icon} width={12} />}
    </Box>
    <Typography
      sx={{
        fontSize: 12,
        fontWeight: bold ? 600 : 400,
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {value.toLocaleString()}
    </Typography>
  </Box>
);

BRow.propTypes = {
  label: PropTypes.string,
  value: PropTypes.number,
  icon: PropTypes.string,
  bold: PropTypes.bool,
};
BreakdownTooltip.propTypes = {
  promptTokens: PropTypes.number,
  completionTokens: PropTypes.number,
  totalTokens: PropTypes.number,
};

const TokenCell = ({ value, data, colId = "total_tokens" }) => {
  const isTotal = colId === "total_tokens";
  const promptTokens = data?.prompt_tokens ?? 0;
  const completionTokens = data?.completion_tokens ?? 0;
  const totalTokens = data?.total_tokens ?? value ?? 0;
  const tokenCount = isTotal ? totalTokens : value ?? data?.[colId] ?? 0;

  if (data?._captureCoverage?.coverage_unknown) {
    return (
      <ObservedUsageValue
        coverage={data._captureCoverage}
        value={`${tokenCount.toLocaleString()} tokens`}
      />
    );
  }

  if (isTotal && !totalTokens && !promptTokens && !completionTokens) {
    return (
      <Typography
        variant="body2"
        sx={{
          fontSize: 12,
          color: "text.disabled",
          px: 1.5,
          width: "100%",
          textAlign: "right",
        }}
      >
        -
      </Typography>
    );
  }

  const hasBreakdown = isTotal && (promptTokens > 0 || completionTokens > 0);

  if (!hasBreakdown) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-end",
          width: "100%",
          px: 1.5,
          height: "100%",
        }}
      >
        <Typography
          variant="body2"
          sx={{
            fontSize: 12,
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
          }}
        >
          {tokenCount.toLocaleString()}
        </Typography>
      </Box>
    );
  }

  // Input, output and total on one line ("58 in / 162 out / 220 total") that fits
  // the column's least width. The total never shrinks; if the column is
  // narrower still, the in/out part ends in "…" rather than the grid cutting
  // the input count off the left. The hover card has the exact counts.
  const fullText = `${promptTokens.toLocaleString()} input, ${completionTokens.toLocaleString()} output, ${totalTokens.toLocaleString()} total tokens`;
  return (
    <Tooltip
      describeChild
      enterTouchDelay={0}
      classes={{ tooltip: "ds-hovercard" }}
      title={
        <BreakdownTooltip
          promptTokens={promptTokens}
          completionTokens={completionTokens}
          totalTokens={totalTokens}
        />
      }
      arrow
      placement="bottom"
      slotProps={{
        tooltip: { sx: { maxWidth: 280 } },
      }}
    >
      <Box
        data-testid="token-in-out-total"
        aria-label={fullText}
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-end",
          width: "100%",
          minWidth: 0,
          height: "100%",
          // The value ends at the header's 12px padding; the left needs less.
          pl: 0.5,
          pr: 1.5,
          gap: 0.75,
          whiteSpace: "nowrap",
          fontSize: 12,
          lineHeight: 1.5,
          fontVariantNumeric: "tabular-nums",
          cursor: "default",
        }}
      >
        <Box
          component="span"
          data-testid="token-in-out"
          sx={{
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            color: "text.secondary",
          }}
        >
          {`${cellCount(promptTokens)} in / ${cellCount(completionTokens)} out /`}
        </Box>
        <Box
          component="span"
          data-testid="token-total"
          sx={{ flexShrink: 0, color: "text.primary", fontWeight: 500 }}
        >
          {`${cellCount(totalTokens)} total`}
        </Box>
      </Box>
    </Tooltip>
  );
};

TokenCell.propTypes = {
  colId: PropTypes.oneOf([
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
  ]),
  value: PropTypes.any,
  data: PropTypes.object,
};

export default React.memo(TokenCell);
