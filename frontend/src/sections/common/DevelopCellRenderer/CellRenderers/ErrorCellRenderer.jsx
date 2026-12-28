/* eslint-disable react/prop-types */
import React, { createContext, useContext } from "react";
import * as ReactQuery from "@tanstack/react-query";

const FALLBACK_QUERY_CLIENT_CONTEXT = createContext(null);
const getQueryClientContext = () => {
  try {
    return ReactQuery.QueryClientContext ?? FALLBACK_QUERY_CLIENT_CONTEXT;
  } catch {
    return FALLBACK_QUERY_CLIENT_CONTEXT;
  }
};
import PropTypes from "prop-types";
import { Box, Button, IconButton, Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { tooltipSlotProp } from "./cellRendererHelper";
import { ORIGIN_OF_COLUMNS } from "src/utils/constants";
import SvgColor from "src/components/svg-color";
import { ShowComponent } from "src/components/show";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useNavigate } from "react-router-dom";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { EXECUTE_CODE_COLUMN_OFFERED } from "src/sections/develop-detail/AddColumn/common";
import { codeCellReason } from "src/sections/develop-detail/AddColumn/ExecuteCode/codeCellReason";
import {
  OPEN_SETTINGS_LABEL,
  SELF_HOST_USAGE_LIMIT_MESSAGE,
} from "src/constants/usageCopy";

// What these two need is on the Billing page: the budgets, the open invoices.
const HELPED_ON_BILLING = new Set(["BUDGET_PAUSED", "PAYMENT_REQUIRED"]);

// Error codes emitted by backend's usage pre-check (see CheckResult.error_code).
const USAGE_LIMIT_CTA = {
  FREE_TIER_LIMIT: "Upgrade for more usage",
  DEVELOPER_CREDITS_EXHAUSTED: "Upgrade for more usage",
  RATE_LIMITED: "Upgrade to raise rate limit",
  ENTITLEMENT_LIMIT: "Upgrade to increase limits",
  ENTITLEMENT_DENIED: "Upgrade plan to unlock",
  BUDGET_PAUSED: "Increase budget to resume",
  PAYMENT_REQUIRED: "Pay the invoice to continue",
  ACCOUNT_SUSPENDED: "Clear dues to reactivate",
  LICENSE_EXPIRED: "Renew license to continue",
  LICENSE_FEATURE_DENIED: "Contact sales to unlock",
  USAGE_LIMIT_EXCEEDED: "Upgrade for more usage",
};

const USAGE_LIMIT_ERROR_CODES = new Set(Object.keys(USAGE_LIMIT_CTA));

const parseValueInfos = (raw) => {
  if (!raw) return null;
  if (typeof raw === "string") {
    try {
      return JSON.parse(raw);
    } catch {
      return null;
    }
  }
  return raw;
};

const DeploymentAwareErrorCell = ({
  valueReason,
  formattedValueReason,
  props,
  onRerun,
}) => {
  const { isCloud } = useDeploymentMode();
  return (
    <ErrorCellRendererBody
      valueReason={valueReason}
      formattedValueReason={formattedValueReason}
      props={props}
      onRerun={onRerun}
      isCloud={isCloud}
    />
  );
};

const ErrorCellRenderer = (cellProps) => {
  const hasQueryClient = Boolean(useContext(getQueryClientContext()));
  return hasQueryClient ? (
    <DeploymentAwareErrorCell {...cellProps} />
  ) : (
    <ErrorCellRendererBody {...cellProps} isCloud />
  );
};

const ErrorCellRendererBody = ({
  valueReason,
  formattedValueReason,
  props,
  onRerun,
  isCloud,
}) => {
  const navigate = useNavigate();
  const canRerunAtCell = props?.originOfColumn === ORIGIN_OF_COLUMNS.EXPERIMENT;
  // Experiment grid columns carry the raw column_config (origin_type) and its
  // rows the rows-API row_id; the camelCase keys are the dataset grid's,
  // which keeps its app fields under colDef.context.
  const col = props?.colDef?.context?.col ?? props?.colDef?.col;
  const showRerun = ["experiment", "evaluation"].includes(
    col?.originType ?? col?.origin_type,
  );

  const columnId = col?.id;

  const rowId = props?.data?.row_id ?? props?.data?.rowId;

  const cellData = props?.data?.[props?.column?.colId];
  const valueInfos = parseValueInfos(
    cellData?.value_infos ?? cellData?.valueInfos,
  );
  const errorCode = valueInfos?.error_code;
  const isUsageLimit = USAGE_LIMIT_ERROR_CODES.has(errorCode);
  const upgradeCta = valueInfos?.upgrade_cta || valueInfos?.upgradeCta;
  const ctaText = isCloud
    ? USAGE_LIMIT_CTA[errorCode] || upgradeCta?.text || "Upgrade for more usage"
    : SELF_HOST_USAGE_LIMIT_MESSAGE;
  const limitMessage =
    valueInfos?.reason ||
    (typeof cellData?.value === "string" ? cellData.value : "Limit reached");

  const helpedOnBilling = HELPED_ON_BILLING.has(errorCode);
  const cloudButtonText = helpedOnBilling ? "Open billing" : "Upgrade";
  const buttonText = isCloud ? cloudButtonText : OPEN_SETTINGS_LABEL;

  const handleUpgrade = (e) => {
    e.stopPropagation();
    navigate(
      !isCloud
        ? paths.dashboard.settings.root
        : helpedOnBilling
          ? paths.dashboard.settings.billing
          : paths.dashboard.settings.pricing,
    );
  };

  if (isUsageLimit) {
    return (
      <CustomTooltip
        show={true}
        title={limitMessage}
        enterDelay={300}
        arrow
        type="black"
        size="small"
        slotProps={tooltipSlotProp}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 0.5,
            height: "100%",
            width: "100%",
            padding: "4px 8px",
          }}
        >
          <Iconify
            icon="solar:lock-linear"
            width={14}
            sx={{ flexShrink: 0, color: "text.primary" }}
          />
          <Typography typography="s2">{ctaText}</Typography>
          <Button
            size="small"
            variant="text"
            onClick={handleUpgrade}
            sx={{
              minWidth: 0,
              color: "primary.main",
              textDecoration: "underline",
              whiteSpace: "nowrap",
              "&:hover": {
                backgroundColor: "transparent",
                textDecoration: "underline",
              },
            }}
          >
            {buttonText}
          </Button>
        </Box>
      </CustomTooltip>
    );
  }

  const codeReason =
    EXECUTE_CODE_COLUMN_OFFERED &&
    (col?.originType ?? col?.origin_type) === "python_code"
      ? codeCellReason(cellData)
      : "";

  if (codeReason) {
    return (
      <CustomTooltip
        show={true}
        title={codeReason}
        enterDelay={500}
        arrow
        type="black"
        size="small"
        slotProps={tooltipSlotProp}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            height: "100%",
            width: "100%",
            px: 1,
            minWidth: 0,
          }}
        >
          <Typography
            typography="s1"
            color="error.main"
            noWrap
            sx={{ minWidth: 0 }}
          >
            {codeReason}
          </Typography>
        </Box>
      </CustomTooltip>
    );
  }

  if (canRerunAtCell) {
    return (
      <Box
        sx={{
          width: "100%",
          height: "100%",
          border: "1px solid",
          borderColor: "status.danger.border",
          boxSizing: "border-box",
        }}
      >
        <Box
          sx={{
            display: "flex",
            justifyContent: showRerun ? "space-between" : "center",
            alignItems: "center",
            height: "100%",
            padding: 1,
            gap: 1,
          }}
        >
          <CustomTooltip
            show={true}
            title={formattedValueReason()}
            enterDelay={500}
            arrow
            type="black"
            size="small"
            slotProps={tooltipSlotProp}
          >
            <Typography
              variant="subtitle2"
              color="error.main"
              fontWeight={"fontWeightRegular"}
              sx={{
                flex: 1,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                overflow: "auto",
                maxHeight: "100%",
              }}
            >
              {formattedValueReason()}
            </Typography>
          </CustomTooltip>
          <ShowComponent condition={showRerun}>
            <IconButton
              sx={{
                width: "36px",
                border: "1px solid",
                color: "primary.main",
              }}
              onClick={(e) => {
                window["__reRunClick"] = true;
                e.stopPropagation();
                onRerun?.({ columnId, rowId });
              }}
            >
              <SvgColor src="/assets/icons/navbar/ic_evaluate.svg" />
            </IconButton>
          </ShowComponent>
        </Box>
      </Box>
    );
  }

  const errorReason =
    (typeof valueReason === "string" && valueReason.trim()) ||
    (typeof valueInfos?.reason === "string" && valueInfos.reason.trim()) ||
    (typeof valueInfos?.error === "string" && valueInfos.error.trim()) ||
    "";
  const rawPreserved =
    valueInfos?.preserved_value ?? valueInfos?.preservedValue;
  const preservedScore =
    rawPreserved !== undefined &&
    rawPreserved !== null &&
    String(rawPreserved).trim() !== ""
      ? String(rawPreserved).trim()
      : "";
  const tooltipContent =
    typeof formattedValueReason === "function" && valueReason?.length
      ? formattedValueReason()
      : errorReason;

  return (
    <CustomTooltip
      show={Boolean(errorReason)}
      title={tooltipContent}
      enterDelay={500}
      enterNextDelay={500}
      leaveDelay={100}
      arrow
      type="info"
      slotProps={tooltipSlotProp}
    >
      <Box
        sx={{
          color: "error.main",
          opacity: 1,
          flex: 1,
          minWidth: 0,
          display: "flex",
          flexDirection: preservedScore && errorReason ? "column" : "row",
          justifyContent: "center",
          alignItems: preservedScore && errorReason ? "flex-start" : "center",
          px: 0.5,
          gap: 0.25,
          overflow: "hidden",
        }}
      >
        {preservedScore ? (
          <Typography
            variant="body2"
            color="text.primary"
            fontWeight={500}
            noWrap
            sx={{ maxWidth: "100%" }}
          >
            {preservedScore}
          </Typography>
        ) : null}
        <Typography
          variant={preservedScore ? "caption" : "body2"}
          color="error.main"
          align={preservedScore ? "left" : "center"}
          noWrap
          sx={{ maxWidth: "100%" }}
        >
          {errorReason || (preservedScore ? "Re-run failed" : "Error")}
        </Typography>
      </Box>
    </CustomTooltip>
  );
};

DeploymentAwareErrorCell.propTypes = ErrorCellRenderer.propTypes = {
  valueReason: PropTypes.any,
  formattedValueReason: PropTypes.func.isRequired,
  props: PropTypes.object,
  onRerun: PropTypes.func,
};

export default React.memo(ErrorCellRenderer);
