import { useRef } from "react";
import { Button } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { LOCK_COPY, lockPair } from "./overview.constants";

// The lock an unlock ends, as its confirmation names it.
export interface UnlockTarget {
  label: string;
  environmentLabel: string | null;
  suiteLabel: string | null;
  // A caller's own body (RL training warns about its runs); the product's otherwise.
  body?: string;
}

interface UnlockConfirmProps {
  // Open while set.
  target: UnlockTarget | null;
  onClose: () => void;
  onConfirm: () => void;
}

// The one confirmation an unlock waits for, wherever it starts: the locked-version
// card, the RL training drawer, or the Unlock in a refused delete. Unlocking ends a
// lock, so it never sends on one click.
export default function UnlockConfirm({
  target,
  onClose,
  onConfirm,
}: UnlockConfirmProps) {
  // Keeps naming the last lock while it fades out.
  const last = useRef(target);
  if (target) last.current = target;
  const shown = last.current;
  return (
    <ConfirmDialog
      open={Boolean(target)}
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 480 } }}
      title={
        shown
          ? LOCK_COPY.unlockTitle(
              lockPair(shown.environmentLabel, shown.suiteLabel),
            )
          : ""
      }
      content={shown ? shown.body ?? LOCK_COPY.unlockBody(shown.label) : null}
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => target && onConfirm()}
        >
          {LOCK_COPY.unlockAction}
        </Button>
      }
    />
  );
}
