import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import TextField from "@mui/material/TextField";

import { RouterLink } from "src/routes/components";

import { useRestoreEntry } from "../api/queries";
import { hubPaths } from "../constants";

// On a tombstone, maintainers can restore the entry (SPEC §3.3) with a note.
// An entry that its publisher had unlisted before it was removed goes back to
// that state, so the page keeps a tombstone. What it says next to the button
// comes from that tombstone: the page reads the entry again after a restore
// and mounts this anew, and the next maintainer to open it reads the same. For
// the same reason the page keeps the note, and what a refused restore said
// (`refused`). The versions in `blockedVersions` stay off the Hub, because their
// files are on the blocklist for another reason. The page names them first, and
// the restore says which ones it named.
export default function RestoreButton({ publisher, name, forPublisher = false, removedAt, blockedVersions = [], allBlocked = false, note, onNote, refused = "", onRefused }) {
  const restore = useRestoreEntry(publisher, name, onRefused);
  const submit = () => {
    onRefused("");
    restore.mutate(
      {
        note: note.trim(),
        ...(removedAt ? { removedAt } : {}),
        ...(blockedVersions.length ? { blockedVersions } : {}),
      },
      { onSuccess: () => onNote("") },
    );
  };
  return (
    <Box sx={{ maxWidth: 560, mx: "auto", width: "100%", display: "flex", gap: 1, alignItems: "flex-start", flexDirection: "column" }}>
      {forPublisher && (
        <Alert severity="info" sx={{ width: "100%" }} data-testid="hub-restore-for-publisher">
          This entry is off the Hub because its publisher wanted that, not because it breaks a rule. Restore it only when they want it public again.
        </Alert>
      )}
      {blockedVersions.length > 0 && (
        <Alert severity="warning" sx={{ width: "100%" }} data-testid="hub-restore-blocked">
          {allBlocked
            ? "The files of every version are on the blocklist for another reason, so there is nothing to restore."
            : `The files of ${blockedVersions.join(", ")} are on the blocklist for another reason. ${blockedVersions.length === 1 ? "This version stays" : "These versions stay"} off the Hub.`}{" "}
          If the block is wrong, lift it on the{" "}
          <Link component={RouterLink} href={hubPaths.reviewBlocklist}>
            Blocklist page
          </Link>{" "}
          first.
        </Alert>
      )}
      <TextField size="small" fullWidth label="Private note for the restore" value={note} onChange={(e) => onNote(e.target.value)} />
      <Button
        variant="outlined"
        size="small"
        disabled={allBlocked || !note.trim() || restore.isPending}
        onClick={submit}
        data-testid="hub-restore-button"
      >
        Restore this entry
      </Button>
      {refused && <Alert severity="error">{refused}</Alert>}
    </Box>
  );
}

RestoreButton.propTypes = {
  publisher: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  forPublisher: PropTypes.bool,
  removedAt: PropTypes.string,
  blockedVersions: PropTypes.arrayOf(PropTypes.string),
  allBlocked: PropTypes.bool,
  note: PropTypes.string.isRequired,
  onNote: PropTypes.func.isRequired,
  refused: PropTypes.string,
  onRefused: PropTypes.func.isRequired,
};
