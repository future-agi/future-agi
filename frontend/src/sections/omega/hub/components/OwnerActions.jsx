import React, { useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ConfirmDialog } from "src/components/custom-dialog";

import {
  MODERATION_NOTE_FIELDS,
  OWNER_CONSEQUENCES,
  YANK_REASON,
} from "../constants";
import { useUnlistOwn, useYankOwn } from "../api/queries";

const [REASON_LOW, REASON_HIGH] = YANK_REASON;

// What a publisher can take back on their own entry (SPEC §3.3): one version,
// with a public reason, or the whole entry. The entry page lists the items in
// its More menu under "Publisher"; `dialogs` holds the confirmation each one
// opens, which says what it does and who can undo it.
export function useOwnerActions({ entry, version, canYank, onYanked }) {
  // The box keeps its action and version while it closes: a yank takes both
  // away from the page behind it.
  const [open, setOpen] = useState(false);
  const [chosen, setChosen] = useState({ action: null, version: null });
  const [reason, setReason] = useState("");
  const publisher = entry.publisher?.handle;
  const ref = `${publisher}/${entry.name}`;
  const yank = useYankOwn(publisher, entry.name);
  const unlist = useUnlistOwn(publisher, entry.name);
  const pending = yank.isPending || unlist.isPending;
  const error = yank.error || unlist.error;
  const yanking = chosen.action === "yank";
  const length = reason.trim().length;
  const ready = !yanking || (length >= REASON_LOW && length <= REASON_HIGH);

  const choose = (key) => {
    yank.reset();
    unlist.reset();
    setReason("");
    setChosen({ action: key, version });
    setOpen(true);
  };
  const submit = async () => {
    if (!open || pending || !ready) return;
    try {
      if (yanking) {
        await yank.mutateAsync({
          version: chosen.version,
          reason: reason.trim(),
        });
        onYanked?.(chosen.version);
      } else await unlist.mutateAsync();
      setOpen(false);
    } catch {
      // The dialog shows the error and stays open.
    }
  };
  const items = [
    ...(canYank ? [{ key: "yank", label: `Yank version ${version}` }] : []),
    { key: "unlist", label: "Unlist this entry" },
  ];
  const dialogs = (
    <ConfirmDialog
      open={open}
      onClose={() => !pending && setOpen(false)}
      closeDisabled={pending}
      title={
        yanking ? `Yank version ${ref}@${chosen.version}?` : `Unlist ${ref}?`
      }
      content={
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
          <Typography typography="s2">
            {yanking
              ? OWNER_CONSEQUENCES.yank_version
              : OWNER_CONSEQUENCES.unlist_entry}
          </Typography>
          {yanking && (
            <TextField
              size="small"
              label={MODERATION_NOTE_FIELDS.yank_version.label}
              helperText={`Shown publicly on the entry page and on downloads of this version. ${REASON_LOW} to ${REASON_HIGH} characters.`}
              error={length > REASON_HIGH}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
            />
          )}
          {error && <Alert severity="error">{error.message}</Alert>}
        </Box>
      }
      action={
        <Button
          variant="contained"
          color="error"
          disabled={!open || pending || !ready}
          onClick={submit}
        >
          {yanking ? "Yank" : "Unlist"}
        </Button>
      }
    />
  );
  return { items, choose, dialogs };
}
