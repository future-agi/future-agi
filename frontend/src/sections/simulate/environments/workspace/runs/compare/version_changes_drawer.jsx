import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import upperFirst from "lodash/upperFirst";

import { useVersionDiff } from "src/api/simulate-environments/versions";
import ErrorState from "src/components/error-state";
import SideDrawer from "../../../components/SideDrawer";
import { COMPARE_COPY, VERSIONS_COPY } from "../../workspace.constants";
import { ChangesSkeleton } from "../../versions/HistorySkeleton";
import VersionDiff from "../../versions/VersionDiff";
import { isEmptyDiff } from "../../versions/isEmptyDiff";
import { compareRunName } from "./compareCells";

const COPY = COMPARE_COPY.versions;
const { detail: DETAIL } = VERSIONS_COPY;

// One piece's changes, from the baseline's version to the run's: not what the
// run's version changed from its own parent, which History shows.
function PieceChanges({ envId, change }) {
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
  else if (isEmptyDiff(piece, data.diff)) body = note(DETAIL.noChange);
  else body = <VersionDiff piece={piece} diff={data.diff} />;
  return (
    <Stack
      component="section"
      spacing={1}
      data-testid={`version-changes-${piece}`}
    >
      <Typography component="h3" sx={{ typography: "m3", fontWeight: 500 }}>
        {upperFirst(COPY.step(change))}
      </Typography>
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
          {changed.changes.map((change) => (
            <PieceChanges
              key={`${change.piece}:${change.from.id}:${change.to.id}`}
              envId={envId}
              change={change}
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
