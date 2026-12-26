import { VersionBadge } from "../versions/VersionBadge";
import { lockedVersionSplitLabel } from "../workspace.constants";

// The locked version a run of a split ran under, as the run reads return it.
export interface RunLockedVersion {
  id: string;
  label: string;
  locked: boolean;
}

export type Split = "train" | "test";

interface LockedVersionSplitTagProps {
  lockedVersion: RunLockedVersion | null;
  split: Split | null;
}

// Names the locked version a run ran under and the split it ran.
export default function LockedVersionSplitTag({
  lockedVersion,
  split,
}: LockedVersionSplitTagProps) {
  const label = lockedVersionSplitLabel(lockedVersion, split);
  return label ? <VersionBadge label={label} /> : null;
}
