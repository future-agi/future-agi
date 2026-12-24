import { Box, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import { ShowComponent } from "src/components/show";
import SvgColor from "src/components/svg-color";
import { copyToClipboard } from "src/utils/utils";
import logger from "src/utils/logger";

const formatCellCost = (cost) => {
  if (typeof cost === "number") {
    return `${cost}`;
  }
  if (!cost) {
    return "-";
  }
  if (cost.pricing_source === "unknown" || cost.total_cost === null) {
    return "Price unknown";
  }
  if (cost.total_cost === undefined) {
    return "-";
  }
  return `${cost.total_cost}`;
};

const RenderMeta = ({ meta, originType, showToken = true, valuesInfo }) => {
  if (
    !["run_prompt", "optimisation", "text", "evaluation"].includes(originType)
  ) {
    return <></>;
  }
  if (!meta || !Object.values(meta).find((value) => value)) {
    return <></>;
  }

  const responseTimeMs = meta?.responseTimeMs ?? meta?.response_time_ms;
  const tokenCount = meta?.tokenCount ?? meta?.token_count;
  const costDisplay =
    originType === "text"
      ? formatCellCost(meta?.cost)
      : originType === "evaluation"
        ? formatCellCost(meta?.cost ?? valuesInfo?.metadata?.cost)
        : valuesInfo?.metadata
          ? formatCellCost(valuesInfo?.metadata?.cost)
          : "-";

  if (
    originType === "evaluation" &&
    costDisplay === "-" &&
    !responseTimeMs &&
    !tokenCount
  ) {
    return <></>;
  }

  logger.debug({ originType, a: meta });

  return (
    <Box
      className="render-meta"
      sx={{ display: "flex", justifyContent: "space-between" }}
    >
      <Box
        sx={{
          display: "flex",
          gap: 2,
          lineHeight: "1.5",
          alignItems: "center",
        }}
      >
        <Box sx={{ display: "flex", gap: 0.5, alignItems: "center" }}>
          <Iconify
            icon="solar:clock-circle-linear"
            width="14px"
            height="14px"
            color="text.secondary"
          />
          <Typography typography="s3" color="text.secondary">
            {responseTimeMs ? `${Math.round(responseTimeMs)} ms` : "-"}
          </Typography>
        </Box>
        <ShowComponent condition={showToken}>
          <Box sx={{ display: "flex", gap: 0.5, alignItems: "center" }}>
            <SvgColor
              src={`/assets/icons/components/ic_stack_coins.svg`}
              sx={{ width: "14px", height: "14px", color: "text.secondary" }}
            />
            <Typography typography="s3" color="text.secondary">
              {tokenCount ? `${tokenCount}` : "-"}
            </Typography>
          </Box>
        </ShowComponent>
        <Box sx={{ display: "flex", alignItems: "center", gap: "4px" }}>
          <Iconify
            icon="solar:dollar-linear"
            width="14px"
            height="14px"
            color="text.secondary"
          />
          <Typography typography="s3" color="text.secondary">
            {costDisplay}
          </Typography>
        </Box>
      </Box>

      <Box
        className="render-meta-copy"
        sx={{ display: "flex", alignItems: "center" }}
      >
        <Iconify
          icon="solar:copy-linear"
          width="13px"
          height="13px"
          color="text.disabled"
          onClick={() => {
            copyToClipboard(valuesInfo?.reason);
            enqueueSnackbar("Copied to clipboard", {
              variant: "success",
            });
          }}
          sx={{
            cursor: "pointer",
          }}
        />
      </Box>
    </Box>
  );
};

RenderMeta.propTypes = {
  meta: PropTypes.object,
  originType: PropTypes.string,
  showToken: PropTypes.bool,
  valuesInfo: PropTypes.any,
};

export default RenderMeta;
