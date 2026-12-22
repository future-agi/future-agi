import React, { useState } from "react";
import ConfirmDialog from "../components/ConfirmDialog";

// Draft removal confirm (D4): the title names the object ("Remove <name>?") and
// stays until the dialog has closed; the one consequence line names the button
// that applies the draft (applyLabel); the action names the verb. Nothing is
// lost until the draft is applied, so the action is primary, not red.
/** @returns {[(name: string, action: () => void) => void, React.ReactElement]} */
export function useConfirmRemoval(applyLabel = "Save & Activate") {
  const [pending, setPending] = useState(null);
  const [open, setOpen] = useState(false);
  const requestRemoval = (name, action) => {
    setPending({ name, action });
    setOpen(true);
  };
  const confirmation = (
    <ConfirmDialog
      open={open}
      title={`Remove ${pending?.name ?? "item"}?`}
      message={`Click ${applyLabel} to apply the removal.`}
      confirmLabel="Remove from draft"
      onClose={() => setOpen(false)}
      onExited={() => setPending(null)}
      onConfirm={() => {
        pending?.action();
        setOpen(false);
      }}
    />
  );
  return [requestRemoval, confirmation];
}
