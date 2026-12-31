import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

import { useVersionDiff } from "src/api/simulate-environments/versions";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import SideDrawer from "../../../components/SideDrawer";
import { COMPARE_COPY, VERSIONS_COPY } from "../../workspace.constants";
import { ChangesSkeleton } from "../../versions/HistorySkeleton";
import { VersionBadge } from "../../versions/VersionBadge";
import { isEmptyDiff } from "../../versions/isEmptyDiff";
import { RunBadge, compareRunName } from "./compareCells";
import VersionChangesList from "./version_changes_list";

const COPY = COMPARE_COPY.versions;
const { detail: DETAIL } = VERSIONS_COPY;

const Arrow = () => (
  <Iconify
    icon="solar:arrow-right-linear"
    width={14}
    sx={{ color: "text.secondary", flexShrink: 0 }}
  />
);

// One of the two runs, with the share of scenarios it passed.
function RunSide({ run, note }) {
  // The same number as the run's pill on the page.
  const rate = run.scenarioCounts ? run.scenarioPassRate : run.passRate;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ flex: 1, minWidth: 0 }}
    >
      <RunBadge ordinal={run.ordinal} colorIndex={run.colorIndex} />
      <Stack sx={{ minWidth: 0 }}>
        <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
          {compareRunName(run)}
        </Typography>
        <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
          {note}
        </Typography>
      </Stack>
      <Typography
        sx={{ typography: "m1", ml: "auto !important", flexShrink: 0 }}
      >
        {rate == null ? "–" : `${rate}%`}
      </Typography>
    </Stack>
  );
}
RunSide.propTypes = {
  run: PropTypes.object.isRequired,
  note: PropTypes.string.isRequired,
};

// One piece's changes, from the baseline's version to the run's: not what the
// run's version changed from its own parent, which History shows.
function PieceChanges({ envId, change, run, baseline }) {
  const { piece, from, to } = change;
  const { data, isLoading, isFetching, refetch } = useVersionDiff(
    envId,
    piece,
    to.id,
    from.id,
  );
  const note = (text) => (
    <Typography sx={{ typography: "s1", color: "text.secondary" }}>
      {text}
    </Typography>
  );
  let body;
  if (isLoading) body = <ChangesSkeleton label={DETAIL.loading} />;
  // A failed refresh keeps the changes it already has.
  else if (!data)
    body = (
      <ErrorState
        title={DETAIL.loadError}
        onRetry={refetch}
        retrying={isFetching}
      />
    );
  else if (data.diff == null) body = note(DETAIL.notComparable);
  else if (isEmptyDiff(piece, data.diff) && !data.diff.restored?.length)
    body = note(DETAIL.noChange);
  else
    body = (
      <VersionChangesList
        envId={envId}
        piece={piece}
        diff={data.diff}
        run={run}
        baseline={baseline}
      />
    );
  return (
    <Stack
      component="section"
      spacing={1}
      data-testid={`version-changes-${piece}`}
    >
      <Stack direction="row" alignItems="center" spacing={0.75}>
        <Typography
          component="h3"
          sx={{ typography: "m3", fontWeight: 500, pr: 0.5 }}
        >
          {COPY.pieces[piece]}
        </Typography>
        <VersionBadge label={COPY.version(from)} />
        <Arrow />
        <VersionBadge label={COPY.version(to)} />
      </Stack>
      {body}
    </Stack>
  );
}
PieceChanges.propTypes = {
  envId: PropTypes.string.isRequired,
  change: PropTypes.shape({
    piece: PropTypes.oneOf(["environment", "suite"]).isRequired,
    from: PropTypes.object.isRequired,
    to: PropTypes.object.isRequired,
  }).isRequired,
  run: PropTypes.object.isRequired,
  baseline: PropTypes.object.isRequired,
};

/** What differs between a compared run's versions and the baseline's. */
export default function VersionChangesDrawer({
  envId,
  open,
  changed,
  onClose,
}) {
  return (
    <SideDrawer
      open={open && !!changed}
      onClose={onClose}
      label={COPY.drawerTitle}
      width={{ xs: "100%", sm: 560 }}
      maxWidth="100vw"
    >
      {changed && (
        <Stack spacing={3} sx={{ p: 2, overflowY: "auto" }}>
          <Stack spacing={0.25} sx={{ pr: 4 }}>
            <Typography component="h2" sx={{ typography: "m1" }}>
              {COPY.drawerTitle}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {COPY.drawerHint(
                compareRunName(changed.run),
                compareRunName(changed.baseline),
              )}
            </Typography>
          </Stack>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 2,
              px: 1.5,
              py: 1.25,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 0.75,
            }}
          >
            <RunSide run={changed.baseline} note={COPY.baseline} />
            <Arrow />
            <RunSide run={changed.run} note={COPY.compared} />
          </Box>
          {changed.changes.map((change) => (
            <PieceChanges
              key={`${change.piece}:${change.from.id}:${change.to.id}`}
              envId={envId}
              change={change}
              run={changed.run}
              baseline={changed.baseline}
            />
          ))}
        </Stack>
      )}
    </SideDrawer>
  );
}
VersionChangesDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  open: PropTypes.bool.isRequired,
  // One `versionChanges` entry; null while no run is picked.
  changed: PropTypes.shape({
    run: PropTypes.object.isRequired,
    baseline: PropTypes.object.isRequired,
    changes: PropTypes.array.isRequired,
  }),
  onClose: PropTypes.func.isRequired,
};
