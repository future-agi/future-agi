import PropTypes from "prop-types";
import { useEffect, useReducer, useRef, useState } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  IconButton,
  Checkbox,
  FormControlLabel,
  Tooltip,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

import { CONSOLE_COPY } from "../build.constants";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import { StopOrbit } from "./BuilderProgress";
// Voice input is temporarily disabled (Web Speech is blocked in Brave); re-enable
// with a server-side transcription path. Kept for that follow-up.
// import VoiceInput from "./VoiceInput";
import { subscribeComposerScaffold } from "./composerScaffoldBus";
import { POLICY_LABEL } from "../../workspace/sources/sources.constants";
import AddSourceMenu from "../../workspace/sources/AddSourceMenu";
import KnowledgeBasePicker from "../../workspace/sources/KnowledgeBasePicker";
import { knowledgeSelectionOf } from "../../buildDrawer/forms/shared/useBuildSources";

const INITIAL = {
  draft: "",
  scaffolds: [],
  files: [],
  policyFiles: [],
  knowledge: [],
};

// Not the build forms' by-name merge: a message can carry two files that share a name.
const sameFile = (a, b) => a.name === b.name && a.size === b.size;

function composerReducer(state, action) {
  switch (action.type) {
    case "draft":
      return { ...state, draft: action.value };
    case "scaffold":
      return state.scaffolds.includes(action.text)
        ? state
        : { ...state, scaffolds: [...state.scaffolds, action.text] };
    case "unscaffold":
      return {
        ...state,
        scaffolds: state.scaffolds.filter((_, i) => i !== action.index),
      };
    // The same file picked twice is attached once.
    case "attach":
      return {
        ...state,
        files: [
          ...state.files,
          ...action.files.filter(
            (file, i) =>
              !state.files.some((one) => sameFile(one, file)) &&
              action.files.findIndex((one) => sameFile(one, file)) === i,
          ),
        ],
      };
    case "policy":
      return {
        ...state,
        policyFiles: action.checked
          ? [...state.policyFiles, action.file]
          : state.policyFiles.filter((f) => f !== action.file),
      };
    case "unattach":
      return {
        ...state,
        files: state.files.filter((_, i) => i !== action.index),
        policyFiles: state.policyFiles.filter(
          (f) => f !== state.files[action.index],
        ),
      };
    // One chip per Knowledge base: picking it again replaces the pick.
    case "attachKnowledge":
      return {
        ...state,
        knowledge: [
          ...state.knowledge.filter(
            (one) => one.selection.kb_id !== action.item.selection.kb_id,
          ),
          action.item,
        ],
      };
    case "unattachKnowledge":
      return {
        ...state,
        knowledge: state.knowledge.filter((_, i) => i !== action.index),
      };
    case "clear":
      return INITIAL;
    default:
      return state;
  }
}

// The message being written. It keeps its own state, so typing doesn't draw the chat above it again.
export default function Composer({
  initialDraft = "",
  onDraftChange,
  onSend,
  onStop,
  canStop = false,
  running = false,
  busy = false,
  stopping = false,
  frozen = false,
  frozenReason,
  locked = false,
  reason,
  unavailable = false,
  answerWithOptions = false,
  canAttach = false,
  attachHold,
  canChooseFilePurpose = false,
  sourceMenu,
}) {
  const [state, dispatch] = useReducer(composerReducer, INITIAL, (initial) => ({
    ...initial,
    draft: initialDraft || "",
  }));
  const { canEdit } = useSimulationAccess();
  const { draft, scaffolds, files, knowledge } = state;
  const draftChangeRef = useRef(onDraftChange);
  draftChangeRef.current = onDraftChange;
  useEffect(() => {
    draftChangeRef.current?.(draft);
  }, [draft]);
  const fileRef = useRef(null);
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [kbOpen, setKbOpen] = useState(false);
  // Lets the owner reopen the Knowledge base picker, after a file it can't read.
  useEffect(() => {
    if (!sourceMenu?.openRef) return undefined;
    const ref = sourceMenu.openRef;
    ref.current = () => setKbOpen(true);
    return () => {
      ref.current = null;
    };
  }, [sourceMenu?.openRef]);
  useEffect(
    () =>
      subscribeComposerScaffold((text) => dispatch({ type: "scaffold", text })),
    [],
  );

  // Frozen === the env is not Live yet, so the builder can't accept edits.
  // Keep typing enabled while building so users can draft messages; block send
  // with an inline note without clearing the draft.
  const hardLocked = !canEdit || answerWithOptions || unavailable;
  const buildingBlocked = !hardLocked && (frozen || running);
  // An open question that takes only its options holds the composer too, saying so.
  const blocked = hardLocked || buildingBlocked;
  const blockedSendMessage =
    frozenReason && frozenReason !== CONSOLE_COPY.frozen
      ? frozenReason
      : CONSOLE_COPY.blockedWhileBuilding;
  const [sendBlocked, setSendBlocked] = useState(false);
  if (sendBlocked && !buildingBlocked) setSendBlocked(false);

  const hasContent =
    draft.trim() ||
    scaffolds.length > 0 ||
    files.length > 0 ||
    knowledge.length > 0;

  // One button: Stop while there's something to stop, Send as soon as the user types.
  const showStop = onStop && (canStop || running) && !locked && !hasContent;

  const send = () => {
    const text = draft.trim();
    const scaffoldText = scaffolds.join(". ");
    const combined = [scaffoldText, text]
      .filter(Boolean)
      .join(scaffoldText && text ? ". " : "");
    if (!combined && !files.length && !knowledge.length) return;
    if (buildingBlocked) {
      setSendBlocked(true);
      if (frozen && typeof enqueueSnackbar === "function") {
        enqueueSnackbar(reason, { variant: "info" });
      }
      return;
    }
    if (hardLocked) return;
    dispatch({ type: "clear" });
    if (knowledge.length)
      onSend?.(combined, files, state.policyFiles, knowledge);
    else if (canChooseFilePurpose && files.length)
      onSend?.(combined, files, state.policyFiles);
    else onSend?.(combined, files);
  };

  return (
    <Box sx={{ px: 3, pb: 3, pt: 1 }}>
      <Box
        sx={{
          p: 1.5,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          transition: "border-color 0.15s ease",
          "&:focus-within": { borderColor: "primary.main" },
        }}
      >
        {scaffolds.length > 0 && (
          <Stack
            direction="row"
            spacing={0.75}
            sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
          >
            {scaffolds.map((s, i) => (
              <Stack
                key={`${s}-${i}`}
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{
                  pl: 1,
                  pr: 0.5,
                  py: 0.25,
                  borderRadius: "4px",
                  bgcolor: "action.selected",
                  maxWidth: "100%",
                }}
              >
                <Iconify
                  icon="solar:magic-stick-3-linear"
                  width={11}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 500,
                    color: "text.secondary",
                    maxWidth: 260,
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                >
                  {s}
                </Typography>
                <IconButton
                  size="small"
                  aria-label={`Remove ${s}`}
                  onClick={() => dispatch({ type: "unscaffold", index: i })}
                  sx={{ p: 0, ml: 0.25 }}
                >
                  <Iconify
                    icon="solar:close-circle-linear"
                    width={12}
                    sx={{ color: "text.disabled" }}
                  />
                </IconButton>
              </Stack>
            ))}
          </Stack>
        )}

        {files.length > 0 && (
          <Stack
            direction="row"
            spacing={0.75}
            sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
          >
            {files.map((file, i) => (
              <Stack
                key={`${file.name}-${file.size}`}
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{
                  px: 1,
                  py: 0.5,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  // Never wider than the composer: the file name truncates first.
                  maxWidth: "100%",
                  minWidth: 0,
                }}
              >
                <Iconify
                  icon="solar:paperclip-linear"
                  width={11}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  title={file.name}
                  sx={{ typography: "s3", flex: 1, minWidth: 0 }}
                >
                  {file.name}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    flexShrink: 0,
                  }}
                >
                  {CONSOLE_COPY.fileSize(file.size)}
                </Typography>
                {canChooseFilePurpose &&
                  file.name.toLowerCase().endsWith(".pdf") && (
                    <FormControlLabel
                      label={
                        state.policyFiles.includes(file)
                          ? POLICY_LABEL
                          : "Reference"
                      }
                      sx={{
                        m: 0,
                        flexShrink: 0,
                        "& .MuiFormControlLabel-label": {
                          typography: "s3",
                          whiteSpace: "nowrap",
                        },
                      }}
                      control={
                        <Checkbox
                          size="small"
                          checked={state.policyFiles.includes(file)}
                          inputProps={{
                            "aria-label": `Use ${file.name} as policy`,
                          }}
                          onChange={(event) =>
                            dispatch({
                              type: "policy",
                              file,
                              checked: event.target.checked,
                            })
                          }
                        />
                      }
                    />
                  )}
                <IconButton
                  size="small"
                  aria-label={`Remove ${file.name}`}
                  onClick={() => dispatch({ type: "unattach", index: i })}
                  sx={{ p: 0, ml: 0.25 }}
                >
                  <Iconify
                    icon="solar:close-circle-linear"
                    width={12}
                    sx={{ color: "text.disabled" }}
                  />
                </IconButton>
              </Stack>
            ))}
          </Stack>
        )}

        {knowledge.length > 0 && (
          <Stack
            direction="row"
            spacing={0.75}
            sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
          >
            {knowledge.map((item, i) => (
              <Stack
                key={item.selection.kb_id}
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{
                  px: 1,
                  py: 0.5,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  maxWidth: "100%",
                  minWidth: 0,
                }}
              >
                <Iconify
                  icon="solar:document-text-linear"
                  width={11}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  title={item.label}
                  sx={{ typography: "s3", flex: 1, minWidth: 0 }}
                >
                  {item.label}
                </Typography>
                <IconButton
                  size="small"
                  aria-label={`Remove ${item.label}`}
                  onClick={() =>
                    dispatch({ type: "unattachKnowledge", index: i })
                  }
                  sx={{ p: 0, ml: 0.25 }}
                >
                  <Iconify
                    icon="solar:close-circle-linear"
                    width={12}
                    sx={{ color: "text.disabled" }}
                  />
                </IconButton>
              </Stack>
            ))}
          </Stack>
        )}

        {/* Row 1: the text field on its own line so long drafts get the full width. */}
        <TextField
          fullWidth
          multiline
          maxRows={8}
          variant="standard"
          placeholder={
            locked
              ? reason
              : answerWithOptions
                ? CONSOLE_COPY.answerWithOptions
                : CONSOLE_COPY.placeholder
          }
          value={draft}
          disabled={hardLocked}
          onChange={(e) => dispatch({ type: "draft", value: e.target.value })}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              send();
            }
          }}
          InputProps={{
            disableUnderline: true,
            sx: { typography: "m3", px: 0.5, py: 0.5 },
          }}
        />

        {/* Row 2: toolbar: attach · flex-spacer · stop · send. */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.25}
          sx={{ mt: 0.5, pl: 0.25 }}
        >
          {/* Voice input disabled for now: the Web Speech API is blocked in
              Brave, so it only works in Chrome/Edge/Safari. Re-enable once a
              server-side transcription endpoint (record -> /audio/transcriptions)
              is wired so it works in every browser. VoiceInput.jsx is kept. */}
          {/* <VoiceInput onTranscript={(text) => dispatch({ type: "draft", value: text })} disabled={blocked} /> */}

          {attachHold && (
            <Tooltip title={attachHold} arrow>
              <span>
                <IconButton
                  aria-label={CONSOLE_COPY.attach}
                  disabled
                  size="small"
                  sx={{ color: "text.secondary" }}
                >
                  <Iconify icon="solar:paperclip-linear" width={14} />
                </IconButton>
              </span>
            </Tooltip>
          )}
          {canAttach && !attachHold && (
            <CustomTooltip
              show={!blocked}
              size="small"
              arrow
              title={CONSOLE_COPY.attach}
            >
              <IconButton
                aria-label={CONSOLE_COPY.attach}
                disabled={blocked}
                onClick={(event) =>
                  sourceMenu
                    ? setMenuAnchor(event.currentTarget)
                    : fileRef.current?.click()
                }
                size="small"
                sx={{ color: "text.secondary" }}
              >
                <Iconify icon="solar:paperclip-linear" width={14} />
              </IconButton>
            </CustomTooltip>
          )}
          {canAttach && sourceMenu && (
            <AddSourceMenu
              anchorEl={menuAnchor}
              onClose={() => setMenuAnchor(null)}
              limits={sourceMenu.limits}
              onAddFiles={(picked) =>
                dispatch({ type: "attach", files: picked })
              }
              onAddKb={
                sourceMenu.knowledgeBase ? () => setKbOpen(true) : undefined
              }
            />
          )}
          {kbOpen && (
            <KnowledgeBasePicker
              envId={sourceMenu?.envId}
              open
              onClose={() => setKbOpen(false)}
              onPick={(pick) => {
                setKbOpen(false);
                dispatch({
                  type: "attachKnowledge",
                  item: knowledgeSelectionOf(pick),
                });
              }}
            />
          )}
          {canAttach && !sourceMenu && (
            <input
              ref={fileRef}
              hidden
              multiple
              type="file"
              accept={CONSOLE_COPY.attachAccept}
              onChange={(event) => {
                const picked = Array.from(event.target.files || []);
                // Cleared so a removed file can be picked again.
                event.target.value = "";
                if (picked.length) dispatch({ type: "attach", files: picked });
              }}
            />
          )}

          <Box flex={1} />

          {showStop ? (
            <Box sx={{ position: "relative", display: "inline-flex" }}>
              {busy && <StopOrbit />}
              <IconButton
                aria-label="Stop"
                title={CONSOLE_COPY.stop}
                disabled={running || stopping}
                onClick={onStop}
                size="small"
                sx={{
                  color: "text.secondary",
                  border: "1px solid",
                  borderColor: busy ? "transparent" : "divider",
                }}
              >
                <Iconify icon="solar:stop-bold" width={12} />
              </IconButton>
            </Box>
          ) : (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.chat}>
              <IconButton
                aria-label="Send"
                disabled={!hasContent || hardLocked}
                onClick={send}
                size="small"
                sx={{
                  bgcolor: hasContent && !blocked ? "primary.main" : undefined,
                  color:
                    hasContent && !blocked ? "primary.contrastText" : undefined,
                  "&:hover": {
                    bgcolor:
                      hasContent && !blocked ? "primary.dark" : undefined,
                  },
                  "&.Mui-disabled": {
                    bgcolor: "action.selected",
                    color: "text.disabled",
                  },
                }}
              >
                <Iconify icon="solar:arrow-up-bold" width={14} />
              </IconButton>
            </ViewerLock>
          )}
        </Stack>
        {sendBlocked && (
          <Typography
            data-testid="builder-send-blocked-note"
            role="status"
            variant="s2"
            color="text.secondary"
            sx={{ mt: 0.5, px: 0.5 }}
          >
            {blockedSendMessage}
          </Typography>
        )}
      </Box>
    </Box>
  );
}

Composer.propTypes = {
  initialDraft: PropTypes.string,
  onDraftChange: PropTypes.func,
  onSend: PropTypes.func,
  onStop: PropTypes.func,
  canStop: PropTypes.bool,
  running: PropTypes.bool,
  // Work is in flight, so Stop shows its orbit.
  busy: PropTypes.bool,
  stopping: PropTypes.bool,
  frozen: PropTypes.bool,
  frozenReason: PropTypes.string,
  // Nothing can be sent for now; `reason` says why.
  locked: PropTypes.bool,
  reason: PropTypes.string,
  unavailable: PropTypes.bool,
  answerWithOptions: PropTypes.bool,
  canAttach: PropTypes.bool,
  attachHold: PropTypes.string,
  canChooseFilePurpose: PropTypes.bool,
  sourceMenu: PropTypes.object,
};
