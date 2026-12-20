import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";

import { LIFECYCLE_COPY } from "./scenarios.constants";
import {
  LIFECYCLE_STATE,
  citationState,
  isNotMeasured,
  lifecycleChip,
  stateText,
  wrongWayRows,
} from "./lifecycleView";
import SourceCompareDialog from "./SourceCompareDialog";
import { NotMeasuredChip } from "./ScenarioTableCells";

const CITATION_TONES = {
  confirmed: "text.secondary",
  changed: "status.warning.fg",
  unconfirmed: "status.danger.fg",
};

const RESULT_TONES = {
  caught: "status.success.fg",
  not_caught: "status.danger.fg",
  not_run: "text.secondary",
};

const SOURCE_KIND_LABELS = {
  rule: "Rule",
  file: "File",
};

function CitationStatus({ state }) {
  if (!state) return null;
  return (
    <Typography
      sx={{
        typography: "s3",
        fontWeight: "fontWeightMedium",
        color: CITATION_TONES[state] || "text.secondary",
        flexShrink: 0,
        whiteSpace: "nowrap",
      }}
    >
      {LIFECYCLE_COPY.citation[state]}
    </Typography>
  );
}
CitationStatus.propTypes = { state: PropTypes.string };

// A rule or file the scenario cites changed: say where, and open the before and after.
function SourceChangedLine({ envId, lifecycle, locked }) {
  const [open, setOpen] = useState(false);
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Typography className="sd-val" sx={{ flex: 1, minWidth: 0 }}>
        {LIFECYCLE_COPY.sourceChanged.line(lifecycle.source_changed_version)}
      </Typography>
      {envId && lifecycle.source_changed_version_id && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => setOpen(true)}
          sx={{ flexShrink: 0 }}
        >
          {LIFECYCLE_COPY.sourceChanged.compare}
        </Button>
      )}
      <SourceCompareDialog
        open={open}
        onClose={() => setOpen(false)}
        envId={envId}
        versionId={lifecycle.source_changed_version_id}
        sources={lifecycle.sources ?? []}
        locked={locked}
      />
    </Stack>
  );
}
SourceChangedLine.propTypes = {
  envId: PropTypes.string,
  lifecycle: PropTypes.object,
  locked: PropTypes.bool,
};

// The drawer's state pill(s) on Header Row 2: always shows an outlined Active pill when live.
export function LifecycleHeaderLine({ row }) {
  const lifecycle = row?.lifecycle;
  if (!lifecycle) return null;
  const chip = lifecycleChip(lifecycle);
  const liveLabel =
    lifecycle.state === LIFECYCLE_STATE.VALIDATED
      ? LIFECYCLE_COPY.validatedLabel
      : LIFECYCLE_COPY.activeLabel;
  return (
    <>
      {chip ? (
        <StatusBadge
          status={chip.key}
          role={chip.tone}
          label={chip.label}
          size="sm"
          dot={false}
        />
      ) : (
        <Box
          component="span"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 1,
            height: 24,
            borderRadius: "6px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            typography: "s1",
            fontWeight: "fontWeightMedium",
            color: "text.primary",
            flexShrink: 0,
          }}
        >
          <Iconify
            icon="solar:check-circle-linear"
            width={14}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
          {liveLabel}
        </Box>
      )}
      <NotMeasuredChip lifecycle={lifecycle} />
    </>
  );
}
LifecycleHeaderLine.propTypes = {
  row: PropTypes.object,
};

// The Status and Cites sheets: why the scenario is in its state, whether it is proved, wrong-way examples, and cited sources.
export function LifecycleSection({
  envId,
  lifecycle,
  Row,
  sectionSx,
  locked = false,
}) {
  if (!lifecycle) return null;
  const examples = wrongWayRows(lifecycle);
  const proof = lifecycle.proof;
  const sources = lifecycle.sources ?? [];

  return (
    <Stack spacing={2.5}>
      <Box data-testid="lifecycle-section">
        <Typography sx={sectionSx}>{LIFECYCLE_COPY.statusTitle}</Typography>
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            "& > .sr + .sr": { borderTop: "1px solid", borderColor: "divider" },
          }}
        >
          <Row label={LIFECYCLE_COPY.stateLabel}>
            <Typography className="sd-val">{stateText(lifecycle)}</Typography>
          </Row>
          {isNotMeasured(lifecycle) && lifecycle.warning_text && (
            <Row label={LIFECYCLE_COPY.notMeasuredLabel}>
              <Typography className="sd-val">{lifecycle.warning_text}</Typography>
            </Row>
          )}
          {lifecycle.source_changed?.length > 0 && (
            <Row label={LIFECYCLE_COPY.sourceChanged.label}>
              <SourceChangedLine
                envId={envId}
                lifecycle={lifecycle}
                locked={locked}
              />
            </Row>
          )}
          {proof && (
            <Row label={LIFECYCLE_COPY.proofLabel}>
              <Typography className="sd-val">
                {proof.proved ? LIFECYCLE_COPY.proved : LIFECYCLE_COPY.notProved}
              </Typography>
            </Row>
          )}
          <Row label={LIFECYCLE_COPY.wrongWay.title}>
            {examples.length ? (
              <Stack spacing={1}>
                {examples.map((one, index) => (
                  <Stack
                    key={`${one.name}-${index}`}
                    direction="row"
                    alignItems="flex-start"
                    spacing={1.5}
                    data-testid="wrong-way-row"
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography
                        className="sd-val"
                        sx={{
                          color: "text.primary",
                          fontWeight: "fontWeightMedium",
                        }}
                      >
                        {one.name}
                      </Typography>
                      {one.why && (
                        <Typography
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {one.why}
                        </Typography>
                      )}
                    </Box>
                    <Typography
                      sx={{
                        typography: "s3",
                        fontWeight: "fontWeightMedium",
                        color: RESULT_TONES[one.result] || "text.secondary",
                        flexShrink: 0,
                        whiteSpace: "nowrap",
                      }}
                    >
                      {LIFECYCLE_COPY.wrongWay[one.result]}
                    </Typography>
                  </Stack>
                ))}
              </Stack>
            ) : (
              <Typography className="sd-val">
                {lifecycle.legacy
                  ? LIFECYCLE_COPY.wrongWay.noneLegacy
                  : LIFECYCLE_COPY.wrongWay.none}
              </Typography>
            )}
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
            >
              {LIFECYCLE_COPY.wrongWay.hint}
            </Typography>
          </Row>
        </Box>
      </Box>

      {sources.length > 0 && (
        <Box data-testid="scenario-cites">
          <Typography sx={sectionSx}>Cites</Typography>
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              "& > .sr + .sr": { borderTop: "1px solid", borderColor: "divider" },
            }}
          >
            {sources.map((one, index) => (
              <Row
                key={`${one.kind}-${one.ref}-${index}`}
                label={SOURCE_KIND_LABELS[one.kind] || LIFECYCLE_COPY.sourcesLabel}
              >
                <Box data-testid="citation">
                  <Stack direction="row" alignItems="flex-start" spacing={1.5}>
                    <Typography
                      className="sd-val"
                      sx={{
                        flex: 1,
                        minWidth: 0,
                        fontWeight: "fontWeightMedium",
                      }}
                    >
                      {one.label}
                    </Typography>
                    <CitationStatus state={citationState(one, lifecycle)} />
                  </Stack>
                  {one.problem && (
                    <Typography
                      sx={{ typography: "s3", color: "status.warning.fg" }}
                    >
                      {one.problem}
                    </Typography>
                  )}
                </Box>
              </Row>
            ))}
          </Box>
        </Box>
      )}
    </Stack>
  );
}
LifecycleSection.propTypes = {
  envId: PropTypes.string,
  lifecycle: PropTypes.object,
  Row: PropTypes.elementType.isRequired,
  sectionSx: PropTypes.object,
  locked: PropTypes.bool,
};
