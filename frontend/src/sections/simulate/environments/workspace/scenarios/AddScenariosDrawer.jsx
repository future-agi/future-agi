import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { harnessEnvironmentQuery } from "src/api/simulate-environments/environment";
import SideDrawer from "../../components/SideDrawer";
import DatasetPanel from "../../evidence/DatasetPanel";
import DraftingProgress from "../../evidence/DraftingProgress";
import ErrorFeedPanel from "../../evidence/ErrorFeedPanel";
import FailingCasesPanel from "../../evidence/FailingCasesPanel";
import ObservePanel from "../../evidence/ObservePanel";
import UploadPanel from "../../evidence/UploadPanel";
import { readHandoff } from "../../evidence/sourcePanel";
import { focusRing } from "../../buildDrawer/drawerStyles";
import { SCENARIOS_COPY } from "./scenarios.constants";

// The five "From what already happened" sources. A source's `Panel` opens below
// the tiles: every pick, the draft settings and the drafting stay in this
// drawer, and nothing here navigates away.
const SOURCES = [
  {
    id: "observe",
    label: "From production",
    blurb: "Traces, sessions or calls",
    icon: "solar:server-linear",
    productionSource: true,
    Panel: ObservePanel,
  },
  {
    id: "error-feed",
    label: "From an Error Feed issue",
    blurb: "Grouped production failures",
    icon: "solar:bug-linear",
    productionSource: true,
    Panel: ErrorFeedPanel,
  },
  {
    id: "failing",
    label: "From failing cases",
    blurb: "Variations of failed or flaky runs",
    icon: "solar:danger-circle-linear",
    Panel: FailingCasesPanel,
  },
  {
    id: "dataset",
    label: "From a dataset",
    blurb: "Each row becomes a draft",
    icon: "solar:database-linear",
    Panel: DatasetPanel,
  },
  {
    id: "files",
    label: "Upload transcript or file",
    blurb: "Transcripts, CSV or JSON",
    icon: "solar:upload-minimalistic-linear",
    Panel: UploadPanel,
  },
];

// Add scenarios.
//
// Scenarios already exist by the time anyone reaches this panel: they are
// derived from the agent when the environment is built. So these sources add
// the ones the derivation could not know to write. The Observe and Datasets
// shortcuts land here through `?add=`, with their picks in router state.
export default function AddScenariosDrawer({
  open,
  onClose,
  env,
  onImported,
  resumeImportId = null,
}) {
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const detailQuery = useQuery(
    harnessEnvironmentQuery(env.id, { enabled: Boolean(open && env?.id) }),
  );
  const allowProductionScenarios =
    detailQuery.data?.settings?.allow_production_scenarios ??
    env?.allowProductionScenarios ??
    true;
  // The pinned footer's slot, where the open panel puts its primary action.
  const [footer, setFooter] = useState(null);
  // The open panel: its source, what it starts with, and a key that remounts
  // it when another panel hands it new picks.
  const [panel, setPanel] = useState(null);
  // An import whose drafting this drawer shows in place of the tiles.
  const [draftingId, setDraftingId] = useState(null);

  useEffect(() => {
    if (!open) {
      setPanel(null);
      setDraftingId(null);
      return;
    }
    setDraftingId(resumeImportId);
    const handoff = readHandoff(searchParams, location.state);
    if (handoff) setPanel({ ...handoff, key: 0 });
    // The hand-off is read once, as the drawer opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const selectSource = (id, preselected = null) =>
    setPanel((prev) => ({
      source: id,
      preselected,
      key: (prev?.key ?? 0) + 1,
    }));

  // One drawer at a time: onImported closes this one as the review opens.
  const review = (importId) => onImported(importId);

  const selected = SOURCES.find((source) => source.id === panel?.source);
  const Panel = selected?.Panel;

  return (
    <SideDrawer open={open} onClose={onClose} width={960}>
      <Stack sx={{ height: "100%" }}>
        <Box
          sx={{
            px: 2.5,
            py: 2,
            // Room for the drawer's own close button.
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
          >
            {SCENARIOS_COPY.addLabel}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
            This environment already has its scenarios. Add the ones it
            couldn&apos;t work out from your agent on its own.
          </Typography>
        </Box>

        {draftingId ? (
          <DraftingProgress
            env={env}
            importId={draftingId}
            onReview={() => review(draftingId)}
            onClose={onClose}
          />
        ) : (
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                fontWeight: "fontWeightMedium",
                mb: 0.75,
              }}
            >
              From what already happened
            </Typography>
            <Box
              sx={{
                display: "grid",
                gap: 1,
                // The design's five tiles to a row, so a tile keeps its size.
                gridTemplateColumns: {
                  xs: "repeat(2, minmax(0, 1fr))",
                  md: "repeat(5, minmax(0, 1fr))",
                },
              }}
            >
              {SOURCES.map((source) => (
                <SourceTile
                  key={source.id}
                  source={source}
                  selected={source.id === panel?.source}
                  off={Boolean(
                    source.productionSource && !allowProductionScenarios,
                  )}
                  onClick={() => selectSource(source.id)}
                />
              ))}
            </Box>
            {Panel ? (
              <Box
                sx={{
                  mt: 2,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  bgcolor: "background.paper",
                }}
              >
                <Panel
                  key={`${panel.source}:${panel.key}`}
                  env={env}
                  preselected={panel.preselected}
                  allowProductionScenarios={allowProductionScenarios}
                  onCreated={setDraftingId}
                  onSelectSource={selectSource}
                  onClose={onClose}
                  footer={footer}
                />
              </Box>
            ) : null}
          </Box>
        )}

        {/* The drafting view has its own footer. */}
        {draftingId ? null : (
          <Stack
            direction="row"
            justifyContent="flex-end"
            gap={1}
            sx={{
              px: 2.5,
              py: 1.75,
              borderTop: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Button
              size="small"
              onClick={onClose}
              sx={{ color: "text.secondary" }}
            >
              Cancel
            </Button>
            {/* No box of its own: the panel's button sits beside Cancel. */}
            <Box ref={setFooter} sx={{ display: "contents" }} />
          </Stack>
        )}
      </Stack>
    </SideDrawer>
  );
}

AddScenariosDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  // The workspace environment: {id, name, testSubject}.
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    allowProductionScenarios: PropTypes.bool,
  }).isRequired,
  // Closes this drawer and opens the review of an import: (importId).
  onImported: PropTypes.func.isRequired,
  // Opens on this import's drafting (Resume in Draft imports).
  resumeImportId: PropTypes.string,
};

// One source: icon, name and one line. The open source's tile is outlined.
function SourceTile({ source, selected, off = false, onClick }) {
  return (
    <ButtonBase
      onClick={onClick}
      aria-pressed={selected}
      sx={{
        display: "flex",
        width: 1,
        minWidth: 0,
        alignItems: "flex-start",
        justifyContent: "flex-start",
        gap: 1,
        px: 1.25,
        py: 1,
        textAlign: "left",
        borderRadius: "8px",
        border: "1px solid",
        borderColor: selected ? "text.primary" : "divider",
        bgcolor: selected
          ? "action.selected"
          : off
            ? "action.hover"
            : "background.paper",
        transition: "border-color .16s ease",
        "&:hover": { borderColor: "text.tertiary" },
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <Iconify
        icon={source.icon}
        width={16}
        sx={{
          color: off ? "text.disabled" : "text.secondary",
          mt: "2px",
          flexShrink: 0,
        }}
      />
      <Box minWidth={0}>
        <Typography
          sx={{
            typography: "s2",
            fontWeight: "fontWeightSemiBold",
            color: off ? "text.secondary" : "text.primary",
          }}
        >
          {source.label}
        </Typography>
        <Typography
          sx={{
            typography: "s3",
            color: off ? "text.secondary" : "text.tertiary",
            display: "-webkit-box",
            WebkitLineClamp: 2,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }}
        >
          {off ? "Off in Settings" : source.blurb}
        </Typography>
      </Box>
    </ButtonBase>
  );
}

SourceTile.propTypes = {
  source: PropTypes.shape({
    label: PropTypes.string.isRequired,
    blurb: PropTypes.string.isRequired,
    icon: PropTypes.string.isRequired,
  }).isRequired,
  selected: PropTypes.bool,
  off: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};
