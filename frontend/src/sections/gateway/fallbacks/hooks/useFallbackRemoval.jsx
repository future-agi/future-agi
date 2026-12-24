import React, { useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";

// Destructive confirm for the Fallbacks page: title "Remove <thing>?", one
// consequence line, Cancel on the left, a red "Remove <thing>" action, and an X.
/** @returns {[(name: string, action: () => void, thing: string) => void, React.ReactElement]} */
export function useFallbackRemoval(applyLabel = "Save & apply") {
  const [pending, setPending] = useState(null);
  const [open, setOpen] = useState(false);
  const requestRemoval = (name, action, thing = "item") => {
    setPending({ name, action, thing });
    setOpen(true);
  };
  const thing = pending?.thing ?? "item";
  const confirmation = (
    <ConfirmDialog
      open={open}
      title={`Remove ${thing}?`}
      message={`"${pending?.name}" is removed when you click ${applyLabel}.`}
      confirmLabel={`Remove ${thing}`}
      confirmColor="error"
      showClose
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
