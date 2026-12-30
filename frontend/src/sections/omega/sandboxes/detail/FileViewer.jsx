import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";

import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { errorToShow } from "src/sections/omega/shared/omegaStates";
import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";

import { readFile, useFileContent, useSaveFile } from "../api/queries";
import { LoadingRows } from "../components/SessionGate";
import SandboxErrorState from "../components/SandboxErrorState";
import SandboxIcon from "../components/SandboxIcon";
import { useFileDrafts } from "../lib/fileDrafts";
import { fromEditorText, toEditorText, usesCrlf } from "../lib/fileMerge";
import { baseName, isPreviewableImage } from "../lib/files";
import { formatBytes, formatDateTime } from "../lib/format";
import FileChangedNotice from "./FileChangedNotice";
import FilePreview from "./FilePreview";

const monoFont =
  '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/** What Save says when the file can't be read first. */
const saveError = (error) =>
  error?.code === "conflict" && error.detail?.state === "hibernated"
    ? new Error("The sandbox went to sleep. Resume it and save again.")
    : error;

/** How often Save starts again when the file changes while it is written. */
const SAVE_ROUNDS = 3;

const isText = (file) => file?.encoding === "utf8" && !file.truncated;

/** A draft over a file's current text. */
const draftOver = (content) => ({
  text: toEditorText(content),
  base: toEditorText(content),
  crlf: usesCrlf(content),
});
const NEW_FILE = { text: "", base: null, crlf: false };

const isDirty = (draft) => draft.text !== (draft.base ?? "");

const sameFile = (a, b) =>
  a === b ||
  (Boolean(a && b) &&
    a.encoding === b.encoding &&
    a.content === b.content &&
    a.bytes === b.bytes &&
    a.modifiedAt === b.modifiedAt);

/**
 * True when saving the draft over `now` (the file in the sandbox, or null when
 * there is none) loses nothing: it is still what the draft started from, it
 * already holds this very text or the one this page sent last, or the person
 * saw this version and chose to replace it.
 */
function mayReplace(draft, now) {
  if ("replaces" in draft && sameFile(draft.replaces, now)) return true;
  if (now === null) return draft.base === null;
  if (!isText(now)) return false;
  const theirs = toEditorText(now.content);
  return [draft.base, draft.text, draft.sent].includes(theirs);
}

/**
 * One file: read it, or edit and save it (an audited write); see an image the
 * sandbox made; download any file. A new file starts in edit mode with no
 * content to read.
 *
 * Text that is not saved is kept (lib/fileDrafts) until it is saved or
 * discarded. Save reads the file again first: when it changed in the sandbox
 * since Edit was pressed, nothing is written and the person decides. The write
 * itself replaces only the file just read, so of two people who save at the
 * same moment the second one decides too.
 */
export default function FileViewer({
  sandboxId,
  path,
  isNew,
  canEdit,
  canDownload = false,
  size,
  download,
  onSaved,
  onClose,
}) {
  const image = !isNew && isPreviewableImage(path);
  // An image is drawn from its bytes (download), so its JSON read is skipped.
  const file = useFileContent(sandboxId, isNew || image ? null : path);
  const drafts = useFileDrafts(sandboxId);
  const [draft, setDraft] = useState(
    () => drafts.read(path) ?? (isNew ? NEW_FILE : null),
  );
  const editing = draft !== null;
  const latest = useRef(draft);
  const shown = useRef(true);
  useEffect(() => {
    shown.current = true;
    return () => {
      shown.current = false;
    };
  }, []);
  const change = (next) => {
    latest.current = next;
    setDraft(next);
    if (next && isDirty(next)) drafts.keep(path, next);
    else drafts.drop(path);
  };
  const [saved, setSaved] = useState(null);
  const [discarding, setDiscarding] = useState(false);
  // The file as Save found it, when it was not what the draft started from.
  const [found, setFound] = useState(null);
  const save = useSaveFile(
    sandboxId,
    path,
    async (api, sent) => {
      for (let round = 1; round <= SAVE_ROUNDS; round += 1) {
        const now = await readFile(api, sandboxId, path).catch((error) => {
          if (error?.pathGone) return null;
          throw saveError(error);
        });
        if (!mayReplace(sent, now)) {
          setFound({ now, at: Date.now() });
          return { file: now, saved: false };
        }
        // The line ends are the file's own, also when they changed meanwhile.
        const crlf = isText(now) ? usesCrlf(now.content) : sent.crlf;
        const content = fromEditorText(sent.text, crlf);
        // Only over the file just read: somebody else may save at this moment.
        const written = await api
          .writeFile(sandboxId, path, content, now)
          .catch((error) => {
            if (error?.code === "file_changed") return null;
            throw error;
          });
        if (written)
          return {
            file: {
              ...written,
              path,
              encoding: "utf8",
              content,
              truncated: false,
            },
            saved: true,
          };
      }
      throw new Error(
        "The file keeps changing in the sandbox, so it was not saved. Save again in a moment.",
      );
    },
    {
      onSaved: (now, sent) => {
        setSaved(now);
        setFound(null);
        // Another tab may have been opened meanwhile, and this one again.
        const typed = shown.current ? latest.current : drafts.read(path);
        // What was typed while the save was on its way is not saved yet.
        change(
          typed && typed.text !== sent.text
            ? { text: typed.text, base: sent.text, crlf: sent.crlf }
            : null,
        );
        onSaved?.();
      },
    },
  );
  const note = useReauthNote(save.error, "Press Save to save it.");
  const submit = () => {
    if (save.isPending) return;
    setSaved(null);
    save.mutate(latest.current);
    // Kept with the text: the file may be left and opened again meanwhile.
    change({ ...latest.current, sent: latest.current.text });
  };

  // The newest thing known about the file in the sandbox: what Save found, or
  // the page's own read, which follows the live watch.
  let known = null;
  if (editing) {
    if (file.error?.pathGone) known = { now: null, at: file.errorUpdatedAt };
    else if (file.data) known = { now: file.data, at: file.dataUpdatedAt };
    if (found && (!known || found.at >= known.at)) known = found;
  }
  const changed = known !== null && !mayReplace(draft, known.now);
  // Nothing is typed yet, or the sandbox already holds this very text (a save
  // that ended after the tab was left): the draft moves on to the new version.
  const theirs =
    known && draft.base !== null && isText(known.now)
      ? toEditorText(known.now.content)
      : null;
  const follow =
    theirs !== null &&
    theirs !== draft.base &&
    (!isDirty(draft) || theirs === draft.text) &&
    !save.isPending
      ? known.now.content
      : null;
  useEffect(() => {
    // The editor may have been closed by a save that ended in this very moment.
    if (follow !== null && latest.current) change(draftOver(follow));
    // Only a newer version of the file is followed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [follow]);

  const discard = () => {
    setDiscarding(false);
    setFound(null);
    save.reset();
    change(null);
    // There is no file to go back to.
    if (isNew || known?.now === null) onClose?.();
  };

  const data = file.data;
  const readError = errorToShow(file);
  // `bytes` is what was read; of a large file that is only its beginning.
  const wholeSize =
    data?.truncated && typeof size === "number" && size > data.bytes
      ? size
      : data?.bytes;
  const text = data?.encoding === "utf8" ? data.content : null;

  let body;
  // The editor comes first: a failed read never takes typed text away.
  if (editing) {
    body = (
      <TextField
        multiline
        fullWidth
        minRows={10}
        maxRows={24}
        value={draft.text}
        onChange={(event) => change({ ...draft, text: event.target.value })}
        onKeyDown={(event) => {
          if (
            (event.ctrlKey || event.metaKey) &&
            event.key.toLowerCase() === "s"
          ) {
            event.preventDefault();
            submit();
          }
        }}
        InputProps={{
          sx: { "& textarea": { fontFamily: monoFont, fontSize: 11 } },
        }}
        inputProps={{
          "aria-label": `Contents of ${path}`,
          "data-testid": "file-editor",
        }}
      />
    );
  } else if (image)
    body = <FilePreview sandboxId={sandboxId} path={path} bytes={size} />;
  else if (!isNew && file.isLoading) body = <LoadingRows rows={3} />;
  else if (!isNew && readError)
    body = (
      <SandboxErrorState
        compact
        error={readError}
        notFoundTitle={readError.pathGone ? "File not found" : undefined}
        onRetry={() => file.refetch()}
      />
    );
  else if (text === null) {
    body = (
      <Typography typography="s1" color="text.secondary">
        Binary file ({formatBytes(wholeSize)}). It isn&apos;t shown here
        {canDownload ? "; download it to open it on your computer." : "."}
      </Typography>
    );
  } else {
    body = (
      <Box
        component="pre"
        data-testid="file-content"
        sx={{
          m: 0,
          p: 1.5,
          maxHeight: 480,
          overflow: "auto",
          fontFamily: monoFont,
          fontSize: 11,
          lineHeight: 1.6,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          bgcolor: "background.neutral",
          borderRadius: 1,
        }}
      >
        {text || " "}
      </Box>
    );
  }

  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}
      data-testid="file-viewer"
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          flexWrap: "wrap",
        }}
      >
        <Box sx={{ minWidth: 0, mr: "auto" }}>
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            sx={{ fontFamily: monoFont, overflowWrap: "anywhere" }}
          >
            {path}
          </Typography>
          {data && !editing && (
            <Typography typography="s2" color="text.secondary">
              {formatBytes(wholeSize)} · modified{" "}
              {formatDateTime(data.modifiedAt)}
              {data.truncated && text !== null
                ? ` · showing the first ${formatBytes(data.bytes)}`
                : ""}
            </Typography>
          )}
          {editing && isDirty(draft) && (
            <Typography
              typography="s2"
              color="warning.main"
              data-testid="file-unsaved"
            >
              Not saved yet
            </Typography>
          )}
          {image && !editing && typeof size === "number" && (
            <Typography typography="s2" color="text.secondary">
              {formatBytes(size)} · image
            </Typography>
          )}
        </Box>
        {canDownload && !isNew && !editing && (
          <LoadingButton
            size="small"
            variant="outlined"
            color="inherit"
            loading={download?.pending === path}
            onClick={() => download?.download(path)}
            startIcon={<SandboxIcon name="download" size={14} />}
            data-testid="file-download"
          >
            Download
          </LoadingButton>
        )}
        {canEdit && !editing && (text !== null || isNew) && !readError && (
          <>
            {data?.truncated && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="file-too-large"
              >
                Too large to edit here. Download it, or change it with a
                command.
              </Typography>
            )}
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => {
                setSaved(null);
                setFound(null);
                save.reset();
                change(text === null ? NEW_FILE : draftOver(text));
              }}
              disabled={data?.truncated}
              data-testid="file-edit"
            >
              Edit
            </Button>
          </>
        )}
        {editing && (
          <Box sx={{ display: "flex", gap: 1 }}>
            <Button
              size="small"
              color="inherit"
              onClick={() => (isDirty(draft) ? setDiscarding(true) : discard())}
              disabled={save.isPending}
              data-testid="file-cancel"
            >
              Cancel
            </Button>
            <LoadingButton
              size="small"
              variant="contained"
              loading={save.isPending}
              onClick={submit}
              data-testid="file-save"
            >
              Save
            </LoadingButton>
          </Box>
        )}
      </Box>
      {save.error && editing && (
        <Alert
          severity="error"
          data-testid="file-save-error"
          action={note?.action}
        >
          {note?.text ?? save.error.message} Your text is still here.
        </Alert>
      )}
      {changed && follow === null && (
        <FileChangedNotice
          path={path}
          base={draft.base}
          text={draft.text}
          now={known.now}
          busy={save.isPending}
          onKeepBoth={(merged) => {
            save.reset();
            change({ ...draftOver(known.now.content), text: merged });
          }}
          onOverwrite={() => {
            change({ ...draft, replaces: known.now });
            submit();
          }}
          onUseTheirs={discard}
        />
      )}
      {saved && !changed && (
        <Typography
          typography="s2"
          color="success.main"
          data-testid="file-saved"
        >
          Saved {formatBytes(saved.bytes)}. The write is recorded in Activity.
        </Typography>
      )}
      {body}
      <ConfirmDialog
        open={discarding}
        title={`Discard your changes to ${baseName(path)}?`}
        body="What you typed is not saved in the sandbox."
        cancelLabel="Keep editing"
        confirmLabel="Discard"
        irreversible
        onClose={() => setDiscarding(false)}
        onConfirm={discard}
      />
    </Box>
  );
}

FileViewer.propTypes = {
  sandboxId: PropTypes.string.isRequired,
  path: PropTypes.string.isRequired,
  isNew: PropTypes.bool,
  canEdit: PropTypes.bool,
  canDownload: PropTypes.bool,
  size: PropTypes.number,
  download: PropTypes.shape({
    download: PropTypes.func,
    pending: PropTypes.string,
  }),
  onSaved: PropTypes.func,
  onClose: PropTypes.func,
};
