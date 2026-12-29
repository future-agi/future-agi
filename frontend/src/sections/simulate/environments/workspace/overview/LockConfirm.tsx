import { useRef } from "react";
import { Button } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { LOCK_COPY } from "./overview.constants";

// The default pair a lock names.
export interface VersionPair {
  environmentVersionId: string | null;
  suiteVersionId: string | null;
}

// The pair the confirmation opened on, and its name.
export interface LockTarget {
  lock: VersionPair;
  pair: string;
  // A caller's own body (RL training adds the split); the product's otherwise.
  body?: string;
}

interface LockConfirmProps {
  // Open while set.
  target: LockTarget | null;
  onClose: () => void;
  onConfirm: (pair: VersionPair) => void;
}

// The one confirmation a lock waits for: the locked-version card's Lock and the RL
// training drawer's. It locks the pair it opened on, which a refresh may since have moved.
export default function LockConfirm({
  target,
  onClose,
  onConfirm,
}: LockConfirmProps) {
  // Keeps naming the last pair while it fades out.
  const last = useRef(target);
  if (target) last.current = target;
  const shown = last.current;
  return (
    <ConfirmDialog
      open={Boolean(target)}
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 480 } }}
      title={shown ? LOCK_COPY.lockTitle(shown.pair) : ""}
      content={shown?.body ?? LOCK_COPY.lockBody}
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => target && onConfirm(target.lock)}
        >
          {LOCK_COPY.lockAction}
        </Button>
      }
    />
  );
}
