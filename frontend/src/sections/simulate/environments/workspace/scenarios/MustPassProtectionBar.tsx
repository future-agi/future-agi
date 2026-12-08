import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ValidateScenariosButton from "./ValidateScenariosButton";
import { LIFECYCLE_COPY } from "./scenarios.constants";

export interface MustPassSummaryData {
  readonly total: number;
  readonly not_protected: number;
  readonly failing_now: number;
  readonly not_proved?: number;
  readonly unrun?: number;
}

export interface MustPassProtectionBarProps {
  readonly envId?: string;
  readonly suiteTotal: number;
  readonly mustPassSummary: MustPassSummaryData | null;
  readonly countsText: string | null;
  readonly archivedCount: number;
  readonly showingArchived: boolean;
  readonly onToggleArchived: () => void;
  readonly mustPassFilterActive: boolean;
  readonly onToggleMustPassFilter: () => void;
  readonly onFilterNotProved?: () => void;
  readonly showValidateControls: boolean;
  readonly reproveCount: number;
}

const FILTER_LINK_SX = {
  typography: "s3",
  color: "text.secondary",
  fontVariantNumeric: "tabular-nums",
  textDecoration: "underline dotted",
  textUnderlineOffset: "3px",
  borderRadius: "4px",
  "&:hover": { color: "text.primary" },
} as const;

export default function MustPassProtectionBar({
  envId,
  suiteTotal,
  mustPassSummary,
  countsText,
  archivedCount,
  showingArchived,
  onToggleArchived,
  mustPassFilterActive,
  onToggleMustPassFilter,
  onFilterNotProved,
  showValidateControls,
  reproveCount,
}: MustPassProtectionBarProps) {
  const hasVisibleCounts = Boolean(countsText && countsText.trim().length > 0);
  if (
    !mustPassSummary &&
    !hasVisibleCounts &&
    archivedCount === 0 &&
    !showValidateControls
  ) {
    return null;
  }

  const mustPassNotProvedCount = mustPassSummary?.not_proved ?? 0;

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      flexWrap="wrap"
      columnGap={1.5}
      rowGap={0.5}
      data-testid="must-pass-protection-bar"
      sx={{ pb: 1, flexShrink: 0 }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={1.25}
        rowGap={0.5}
      >
        {mustPassSummary && (
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            columnGap={1.25}
            rowGap={0.5}
          >
            <ButtonBase
              data-testid="scenarios-must-pass-banner"
              aria-pressed={mustPassFilterActive}
              onClick={onToggleMustPassFilter}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.625,
                px: mustPassFilterActive ? 0.75 : 0.25,
                py: 0.25,
                borderRadius: "6px",
                typography: "s3",
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                color: mustPassFilterActive ? "primary.main" : "text.primary",
                bgcolor: mustPassFilterActive
                  ? "primary.lighter"
                  : "transparent",
                "&:hover": {
                  bgcolor: mustPassFilterActive
                    ? "primary.lighter"
                    : "action.hover",
                },
              }}
            >
              <Iconify
                icon={
                  mustPassFilterActive
                    ? "solar:shield-check-bold"
                    : "solar:shield-check-linear"
                }
                width={15}
                sx={{
                  color: mustPassFilterActive
                    ? "primary.main"
                    : "text.secondary",
                }}
              />
              <Box component="span">
                {`Must-pass ${mustPassSummary.total} · of ${suiteTotal} ${suiteTotal === 1 ? "scenario" : "scenarios"}`}
              </Box>
            </ButtonBase>

            {mustPassSummary.not_protected > 0 && (
              <ButtonBase
                onClick={onToggleMustPassFilter}
                sx={FILTER_LINK_SX}
              >
                {`${mustPassSummary.not_protected} not protected`}
              </ButtonBase>
            )}

            {mustPassSummary.failing_now > 0 && (
              <ButtonBase
                onClick={onToggleMustPassFilter}
                sx={FILTER_LINK_SX}
              >
                {`${mustPassSummary.failing_now} must-pass failing now`}
              </ButtonBase>
            )}
          </Stack>
        )}

        {(hasVisibleCounts || archivedCount > 0) && (
          <Stack direction="row" alignItems="center" spacing={0.75}>
            {hasVisibleCounts && (
              <>
                {mustPassSummary && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    ·
                  </Typography>
                )}
                <Tooltip
                  arrow
                  title={
                    mustPassNotProvedCount > 0
                      ? `${mustPassNotProvedCount} must-pass not proved`
                      : ""
                  }
                >
                  <Box component="span" sx={{ display: "inline-flex" }}>
                    {onFilterNotProved &&
                    countsText &&
                    countsText.includes("not proved") ? (
                      <ButtonBase
                        data-testid="lifecycle-counts"
                        onClick={onFilterNotProved}
                        sx={FILTER_LINK_SX}
                      >
                        {countsText}
                      </ButtonBase>
                    ) : (
                      <Typography
                        data-testid="lifecycle-counts"
                        sx={{
                          typography: "s3",
                          color: "text.secondary",
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {countsText}
                      </Typography>
                    )}
                  </Box>
                </Tooltip>
              </>
            )}
            {archivedCount > 0 && (
              <Tooltip
                arrow
                describeChild
                title={LIFECYCLE_COPY.countsArchivedHint(showingArchived)}
              >
                <Button
                  size="small"
                  color="inherit"
                  aria-pressed={showingArchived}
                  onClick={onToggleArchived}
                  sx={{
                    typography: "s3",
                    minWidth: 0,
                    px: 0.75,
                    color: showingArchived ? "text.primary" : "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {LIFECYCLE_COPY.countsArchived(archivedCount)}
                </Button>
              </Tooltip>
            )}
          </Stack>
        )}
      </Stack>

      {showValidateControls && envId && (
        <Stack direction="row" alignItems="center" spacing={1} sx={{ ml: "auto" }}>
          <ValidateScenariosButton
            envId={envId}
            reproveAll
            quiet
            label={LIFECYCLE_COPY.validate.reproveAll}
            confirmCount={reproveCount}
          />
        </Stack>
      )}
    </Stack>
  );
}
