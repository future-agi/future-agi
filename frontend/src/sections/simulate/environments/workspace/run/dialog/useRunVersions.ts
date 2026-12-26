import { useMemo, useState } from "react";
import {
  VERSION_PIECES,
  currentLockedVersion,
  useEnvironmentVersions,
} from "src/api/simulate-environments/versions";
import type {
  InitialPicks,
  Piece,
  RunEnv,
  Version,
  VersionPicks,
  Versions,
} from "./runDialog.types";

const PIECES = VERSION_PIECES as Piece[];
// Offered: active versions, agent versions whose check passed, and always the default.
export const PICKABLE = PIECES;
// An older release-backed environment or scenario version, which no run plays, is marked
// unpickable by the server and isn't offered.
const offered = (piece: Piece, version: Version) =>
  version.isDefault ||
  (piece === "agent"
    ? version.pickable
    : version.status === "active" && version.pickable !== false);

/**
 * The version of each piece (agent, environment, scenarios) a run uses: the ones that can be picked, the one picked
 * or its default, and the lock of the picked pair.
 */
export default function useRunVersions(
  env: RunEnv | undefined,
  { open, initialPicks }: { open?: boolean; initialPicks?: InitialPicks },
) {
  const versioned = Boolean(env?.versioning?.enabled);
  const versions = useEnvironmentVersions(env?.id, {
    enabled: open && versioned,
  });
  const data = versions.data as Versions | undefined;
  const lookupFailed = versioned && versions.isError;
  const versionsReady =
    !versioned || (!versions.isLoading && Boolean(data) && !lookupFailed);
  const [overrides, setOverrides] = useState<VersionPicks>(() =>
    Object.fromEntries(
      PICKABLE.filter((piece) => initialPicks?.[piece]).map((piece) => [
        piece,
        initialPicks?.[piece],
      ]),
    ),
  );

  const options = useMemo(
    () =>
      Object.fromEntries(
        PIECES.map((piece) => [
          piece,
          (data?.[piece] || []).filter((version) => offered(piece, version)),
        ]),
      ) as Record<Piece, Version[]>,
    [data],
  );
  // Agent versions a run can't take yet stay listed, greyed, with why, so none looks missing.
  const unoffered = useMemo(
    () =>
      (data?.agent || []).filter(
        (version) =>
          !offered("agent", version) && version.status !== "discarded",
      ),
    [data],
  );
  const defaultId = (piece: Piece): string | null =>
    data?.defaults?.[piece]?.id || null;
  const selected = Object.fromEntries(
    PIECES.map((piece) => {
      const pick = PICKABLE.includes(piece) ? overrides[piece] : null;
      const valid = pick && options[piece].some((one) => one.id === pick);
      return [piece, valid ? pick : defaultId(piece)];
    }),
  ) as Record<Piece, string | null>;
  const picks = Object.fromEntries(
    PICKABLE.filter(
      (piece) => selected[piece] && selected[piece] !== defaultId(piece),
    ).map((piece) => [piece, selected[piece]]),
  ) as VersionPicks;

  const suite = options.suite.find((one) => one.id === selected.suite);
  const environment = options.environment.find(
    (one) => one.id === selected.environment,
  );
  const lockedVersion = currentLockedVersion(
    data?.lockedVersions,
    selected.environment,
    selected.suite,
  );

  return {
    versioned,
    data,
    isLoading: versions.isLoading,
    error: versions.error,
    refetch: versions.refetch,
    lookupFailed,
    versionsReady,
    options,
    unoffered,
    overrides,
    setOverrides,
    defaultId,
    selected,
    picks,
    suite,
    environment,
    lockedVersion,
  };
}
