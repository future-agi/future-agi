import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  List,
  ListItemButton,
  ListItemText,
  Stack,
  TextField,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import axios from "src/utils/axios";
import {
  FOLDERS_URL,
  folderErrorSentence,
  moveDatasetsToFolder,
  useRealFolderInventory,
  useRefreshFolders,
} from "./realFolderApi";

export default function RealMoveToFolderDialog({ datasets, onClose, onDone }) {
  const [target, setTarget] = useState(undefined);
  const [newPath, setNewPath] = useState("");
  const [createdFolder, setCreatedFolder] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const inventory = useRealFolderInventory(true);
  const refresh = useRefreshFolders();
  const trimmedNewPath = newPath.trim();
  const submit = async () => {
    setBusy(true);
    setError("");
    let folderCreated = false;
    try {
      let folderId = target;
      if (trimmedNewPath) {
        if (createdFolder && createdFolder.path === trimmedNewPath) {
          folderId = createdFolder.id;
        } else {
          const created = await axios.post(FOLDERS_URL, {
            path: trimmedNewPath,
          });
          const createdId = created?.data?.result?.id;
          if (!createdId) {
            throw new Error(
              "Couldn't create the folder. Refresh and try again.",
            );
          }
          folderId = createdId;
          folderCreated = true;
          setCreatedFolder({ path: trimmedNewPath, id: createdId });
          setTarget(createdId);
        }
      }
      try {
        await moveDatasetsToFolder(datasets, folderId);
      } catch (moveErr) {
        if (folderCreated) {
          await refresh().catch(() => {});
        }
        throw moveErr;
      }
      await refresh();
      onDone?.({
        message: `Moved ${datasets.length} dataset${datasets.length === 1 ? "" : "s"}`,
        variant: "success",
      });
      onClose();
    } catch (err) {
      setError(folderErrorSentence(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <ClosableDialog
      open
      onClose={busy ? undefined : onClose}
      fullWidth
      maxWidth="xs"
      aria-labelledby="move-folder-title"
    >
      <DialogTitle id="move-folder-title">Move to folder</DialogTitle>
      <DialogContent>
        {inventory.isError ? (
          <Alert severity="error">
            {folderErrorSentence(inventory.error)}{" "}
            <Button onClick={() => inventory.refetch()}>Retry</Button>
          </Alert>
        ) : (
          <Stack spacing={1.5}>
            <List aria-label="Destination folders" disablePadding>
              {[
                { id: null, path: "No folder" },
                ...(inventory.data?.folders ?? []),
              ].map((folder) => (
                <ListItemButton
                  key={folder.id ?? "none"}
                  selected={!trimmedNewPath && target === folder.id}
                  aria-selected={!trimmedNewPath && target === folder.id}
                  disabled={busy || inventory.isLoading}
                  onClick={() => {
                    setTarget(folder.id);
                    setNewPath("");
                  }}
                >
                  <ListItemText primary={folder.path} />
                </ListItemButton>
              ))}
            </List>
            <TextField
              fullWidth
              size="small"
              label="New folder"
              placeholder="support/billing"
              value={newPath}
              disabled={busy || inventory.isLoading}
              onChange={(event) => {
                setNewPath(event.target.value);
                if (error) setError("");
              }}
              helperText="Or type a new folder path to create it and move there."
            />
          </Stack>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={submit}
          disabled={
            busy ||
            (!trimmedNewPath && target === undefined) ||
            inventory.isLoading ||
            inventory.isError
          }
        >
          Move
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

RealMoveToFolderDialog.propTypes = {
  datasets: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string }))
    .isRequired,
  onClose: PropTypes.func.isRequired,
  onDone: PropTypes.func,
};
