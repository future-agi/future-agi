import React, {
  useState,
  useCallback,
  useRef,
  useEffect,
  useMemo,
} from "react";
import Chip from "@mui/material/Chip";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import TextField from "@mui/material/TextField";
import IconButton from "@mui/material/IconButton";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import ListItemText from "@mui/material/ListItemText";
import Switch from "@mui/material/Switch";
import Divider from "@mui/material/Divider";
import CircularProgress from "@mui/material/CircularProgress";
import { alpha, useTheme } from "@mui/material/styles";
import { useRouter } from "src/routes/hooks";
import Iconify from "src/components/iconify";
import useFalconStore from "../store/useFalconStore";
import { skillIcon } from "../helpers/skillIcon";
import { uploadFile } from "../hooks/useFalconAPI";
import ContextSelector from "./ContextSelector";
import SlashCommandPicker from "./SlashCommandPicker";
import AttachedFileChip from "./AttachedFileChip";
import { paths } from "src/routes/paths";

const MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024;
const FILE_TOO_LARGE_MESSAGE = "Files must be 10 MB or smaller.";

function notifyFileTooLarge() {
  enqueueSnackbar(FILE_TOO_LARGE_MESSAGE, { variant: "error" });
}

function notifyUploadError(error) {
  enqueueSnackbar(
    typeof error?.detail === "string" && error.detail
      ? error.detail
      : "File upload failed. Please try again.",
    { variant: "error" },
  );
}

export default function ChatInput({
  onSend,
  onStop,
  store: useChatStore = useFalconStore,
}) {
  const [text, setText] = useState("");
  const [slashDismissed, setSlashDismissed] = useState(false);
  const [isUploading, setIsUploading] = useState(false);
  const theme = useTheme();
  const inputContainerRef = useRef(null);
  const fileInputRef = useRef(null);
  const pickerRef = useRef(null);
  const textFieldRef = useRef(null);
  const isStreaming = useChatStore((s) => s.isStreaming);
  const resetChat = useChatStore((s) => s.resetChat);
  const setCurrentConversation = useChatStore((s) => s.setCurrentConversation);
  const triggerSkillsMenu = useChatStore((s) => s.triggerSkillsMenu);
  const currentConversationId = useChatStore((s) => s.currentConversationId);
  const attachedFiles = useChatStore((s) => s.attachedFiles);
  const addAttachedFile = useChatStore((s) => s.addAttachedFile);
  const removeAttachedFile = useChatStore((s) => s.removeAttachedFile);
  const skills = useChatStore((s) => s.skills);
  const pendingPrompt = useChatStore((s) => s.pendingPrompt);
  const clearPendingPrompt = useChatStore((s) => s.clearPendingPrompt);

  // Reset dismissed flag when text changes so picker can reappear
  useEffect(() => {
    setSlashDismissed(false);
  }, [text]);

  // Hydrate from a pending prompt set by external callers (e.g. "Fix with
  // Falcon" buttons or the empty-state quick actions). Prefill only — user
  // still presses send. Consume once to avoid re-hydrating on every re-render.
  // After prefill, focus the textarea, scroll it to the top so the start of
  // the prompt is visible, and place the caret at the end so the user can
  // immediately edit/append.
  useEffect(() => {
    if (!pendingPrompt) return;
    setText(pendingPrompt);
    clearPendingPrompt();
    requestAnimationFrame(() => {
      const ta = textFieldRef.current?.querySelector("textarea");
      if (!ta) return;
      ta.focus();
      ta.scrollTop = 0;
      const end = pendingPrompt.length;
      ta.setSelectionRange(end, end);
    });
  }, [pendingPrompt, clearPendingPrompt]);

  // Detect skill slugs in text for inline chip display
  const detectedSkills = useMemo(() => {
    if (!text || !skills?.length) return [];
    const matches = text.match(/\/([a-z0-9-]+)/gi) || [];
    return matches
      .map((m) => skills.find((s) => s.slug === m.slice(1)))
      .filter(Boolean);
  }, [text, skills]);

  // Reserve a comfortable preview window for prefilled prompts so the user can
  // read what was inserted without scrolling immediately. Empty / short input
  // stays as a single row so the empty-state UI doesn't feel bloated.
  const computedMinRows = useMemo(() => {
    if (!text) return 1;
    if (text.length > 240) return 6;
    if (text.length > 120) return 4;
    if (text.length > 60) return 2;
    return 1;
  }, [text]);

  const placeholder = currentConversationId
    ? "Ask a follow-up..."
    : "Ask anything...";

  const MAX_LENGTH = 10000;

  const handleSend = useCallback(() => {
    const trimmed = text.trim();
    const hasFiles = useChatStore.getState().attachedFiles.length > 0;
    if (!trimmed && !hasFiles) return;
    onSend?.(trimmed.slice(0, MAX_LENGTH) || "See attached files");
    setText("");
  }, [text, onSend, useChatStore]);

  const handleFileSelect = useCallback(
    async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      // Reset input so same file can be re-selected
      e.target.value = "";

      if (file.size > MAX_FILE_SIZE_BYTES) {
        notifyFileTooLarge();
        return;
      }

      setIsUploading(true);
      try {
        const resp = await uploadFile(file);
        if (resp.status && resp.result) {
          addAttachedFile(resp.result);
        } else {
          notifyUploadError(resp);
        }
      } catch (error) {
        notifyUploadError(error);
      } finally {
        setIsUploading(false);
      }
    },
    [addAttachedFile],
  );

  const handleKeyDown = (e) => {
    // Delegate to slash command picker first (arrow keys, enter, escape)
    if (pickerRef.current?.handleKeyDown?.(e)) return;

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleSlashSelect = useCallback(
    (cmd) => {
      if (!cmd) {
        // Escape pressed — hide picker without clearing text
        setSlashDismissed(true);
        return;
      }

      // Handle skill commands — insert slash command inline, user types after it
      if (cmd.type === "skill" && cmd.skill) {
        setText(`/${cmd.skill.slug} `);
        return;
      }

      setText("");

      // Handle system commands
      if (cmd.command === "/clear") {
        resetChat();
        setCurrentConversation(null);
      }
    },
    [onSend, triggerSkillsMenu, resetChat, setCurrentConversation],
  );

  const router = useRouter();
  const connectors = useFalconStore((s) => s.connectors);
  const [plusMenuAnchor, setPlusMenuAnchor] = useState(null);
  const [connectorsSubmenu, setConnectorsSubmenu] = useState(null);
  const [isDragging, setIsDragging] = useState(false);

  const handleDragOver = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(true);
  }, []);

  const handleDragLeave = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
  }, []);

  const handleDrop = useCallback(
    async (e) => {
      e.preventDefault();
      e.stopPropagation();
      setIsDragging(false);
      const files = Array.from(e.dataTransfer?.files || []);
      const validFiles = files
        .filter((f) => f.size <= MAX_FILE_SIZE_BYTES)
        .slice(0, 5);
      if (files.some((f) => f.size > MAX_FILE_SIZE_BYTES)) {
        notifyFileTooLarge();
      }
      if (validFiles.length === 0) return;

      setIsUploading(true);
      try {
        const results = await Promise.allSettled(
          validFiles.map((file) => uploadFile(file)),
        );
        for (const result of results) {
          if (
            result.status === "fulfilled" &&
            result.value.status &&
            result.value.result
          ) {
            addAttachedFile(result.value.result);
          } else {
            notifyUploadError(
              result.status === "rejected" ? result.reason : result.value,
            );
          }
        }
      } catch (error) {
        notifyUploadError(error);
      } finally {
        setIsUploading(false);
      }
    },
    [addAttachedFile],
  );

  const handlePlusClick = (e) => setPlusMenuAnchor(e.currentTarget);
  const handlePlusClose = () => {
    setPlusMenuAnchor(null);
    setConnectorsSubmenu(null);
  };
  const handleConnectorsHover = (e) => setConnectorsSubmenu(e.currentTarget);

  return (
    <Box
      sx={{
        px: 2,
        pb: 0.5,
        pt: 1,
        maxWidth: 800,
        width: "100%",
        mx: "auto",
      }}
    >
      <Box
        ref={inputContainerRef}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        sx={{
          position: "relative",
          border: isDragging ? 2 : 1,
          borderColor: isDragging ? "primary.main" : "border.default",
          borderStyle: isDragging ? "dashed" : "solid",
          borderRadius: "12px",
          overflow: "visible",
          bgcolor: isDragging
            ? alpha(theme.palette.primary.main, 0.04)
            : "background.paper",
          transition: "border-color 0.2s ease",
          "&:focus-within": {
            borderColor: "border.hover",
          },
        }}
      >
        <SlashCommandPicker
          inputText={slashDismissed ? "" : text}
          onSelect={handleSlashSelect}
          anchorRef={inputContainerRef}
          pickerRef={pickerRef}
        />

        {/* Hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          hidden
          accept=".txt,.csv,.html,.md,.json,.pdf,.xlsx,.docx,.png,.jpg,.jpeg,.gif,.webp"
          onChange={handleFileSelect}
        />

        {/* Attached files chips */}
        {attachedFiles.length > 0 && (
          <Box
            sx={{
              display: "flex",
              flexWrap: "wrap",
              gap: 0.75,
              px: 2,
              pt: 1.5,
              pb: 0,
            }}
          >
            {attachedFiles.map((f) => (
              <AttachedFileChip
                key={f.id}
                file={f}
                onRemove={removeAttachedFile}
              />
            ))}
            {isUploading && (
              <Box
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.75,
                  px: 1.25,
                  py: 0.5,
                }}
              >
                <CircularProgress size={14} />
                <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
                  Uploading...
                </Typography>
              </Box>
            )}
          </Box>
        )}

        {/* Detected skill chips — shown when user types /skill-slug */}
        {detectedSkills.length > 0 && (
          <Box
            sx={{
              display: "flex",
              flexWrap: "wrap",
              gap: 0.5,
              px: 2,
              pt: 1.5,
              pb: 0,
            }}
          >
            {detectedSkills.map((s) => (
              <Chip
                key={s.slug}
                icon={
                  <Iconify
                    icon={skillIcon(s.icon, "solar:bolt-linear")}
                    width={13}
                  />
                }
                label={s.name}
                size="small"
                onDelete={() => {
                  // Remove the /slug from text
                  setText((prev) =>
                    prev.replace(`/${s.slug}`, "").replace(/\s+/g, " ").trim(),
                  );
                }}
                sx={{
                  bgcolor: alpha(theme.palette.primary.main, 0.12),
                  color: "primary.main",
                  "& .MuiChip-icon": { color: "primary.main" },
                  "& .MuiChip-deleteIcon": {
                    color: alpha(theme.palette.primary.main, 0.4),
                    "&:hover": { color: "primary.main" },
                  },
                }}
              />
            ))}
          </Box>
        )}

        <TextField
          fullWidth
          multiline
          minRows={computedMinRows}
          maxRows={12}
          placeholder={placeholder}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={handleKeyDown}
          disabled={isStreaming}
          variant="standard"
          ref={textFieldRef}
          InputProps={{
            disableUnderline: true,
          }}
          sx={{
            px: 2,
            pt: 1.5,
            pb: 0.5,
            "& .MuiInputBase-input": {
              fontSize: 11,
              lineHeight: 1.6,
              color: "text.primary",
              "&::placeholder": {
                color: "text.disabled",
                opacity: 1,
              },
            },
            "& textarea": {
              overflowY: "auto",
            },
          }}
        />

        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            px: 1,
            pb: 0.75,
            pt: 0,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
            <ContextSelector store={useChatStore} />
            <IconButton
              size="small"
              title="Attach file"
              onClick={() => fileInputRef.current?.click()}
              disabled={isUploading}
              sx={{
                color: "text.disabled",
                "&:hover": { color: "text.secondary" },
              }}
            >
              <Iconify
                icon={isUploading ? "mdi:loading" : "solar:paperclip-linear"}
                width={18}
                sx={
                  isUploading
                    ? {
                        animation: "spin 1s linear infinite",
                        "@keyframes spin": {
                          "100%": { transform: "rotate(360deg)" },
                        },
                      }
                    : {}
                }
              />
            </IconButton>
            <IconButton
              size="small"
              title="More"
              onClick={handlePlusClick}
              sx={{
                color: "text.disabled",
                "&:hover": { color: "text.secondary" },
              }}
            >
              <Iconify icon="solar:add-linear" width={18} />
            </IconButton>

            {/* Plus menu */}
            <Menu
              anchorEl={plusMenuAnchor}
              open={Boolean(plusMenuAnchor)}
              onClose={handlePlusClose}
              anchorOrigin={{ vertical: "top", horizontal: "left" }}
              transformOrigin={{ vertical: "bottom", horizontal: "left" }}
              slotProps={{
                paper: {
                  sx: {
                    borderRadius: "12px",
                    minWidth: 240,
                  },
                },
              }}
            >
              <MenuItem
                onClick={() => {
                  handlePlusClose();
                  // Delay click to ensure menu closes first
                  setTimeout(() => fileInputRef.current?.click(), 100);
                }}
                disabled={isUploading}
                sx={{ gap: 1.5, py: 1 }}
              >
                <Iconify
                  icon="solar:paperclip-linear"
                  width={18}
                  sx={{ color: "text.secondary" }}
                />
                <ListItemText
                  primary={isUploading ? "Uploading..." : "Attach files"}
                  primaryTypographyProps={{ fontSize: 11 }}
                />
              </MenuItem>

              <MenuItem
                onMouseEnter={handleConnectorsHover}
                sx={{ gap: 1.5, py: 1, justifyContent: "space-between" }}
              >
                <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
                  <Iconify
                    icon="solar:widget-linear"
                    width={14}
                    sx={{ color: "text.secondary" }}
                  />
                  <Typography sx={{ fontSize: 11 }}>Connectors</Typography>
                </Box>
                <Iconify
                  icon="solar:alt-arrow-right-linear"
                  width={14}
                  sx={{ color: "text.disabled" }}
                />
              </MenuItem>
            </Menu>

            {/* Connectors submenu */}
            <Menu
              anchorEl={connectorsSubmenu}
              open={Boolean(connectorsSubmenu) && Boolean(plusMenuAnchor)}
              onClose={() => setConnectorsSubmenu(null)}
              anchorOrigin={{ vertical: "top", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "left" }}
              slotProps={{
                paper: {
                  sx: {
                    borderRadius: "12px",
                    minWidth: 240,
                    ml: 0.5,
                  },
                },
              }}
            >
              {(connectors || []).length > 0 ? (
                (connectors || []).map((c) => (
                  <MenuItem
                    key={c.id}
                    sx={{ gap: 1.5, py: 0.75, justifyContent: "space-between" }}
                  >
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                      <Box
                        sx={{
                          width: 8,
                          height: 8,
                          borderRadius: "50%",
                          bgcolor: c.is_verified
                            ? "success.main"
                            : "text.disabled",
                        }}
                      />
                      <Typography sx={{ fontSize: 11 }}>{c.name}</Typography>
                    </Box>
                    <Switch size="small" checked={c.is_active !== false} />
                  </MenuItem>
                ))
              ) : (
                <MenuItem disabled sx={{ py: 1 }}>
                  <Typography
                    sx={{
                      fontSize: 11,
                      fontStyle: "italic",
                      color: "text.disabled",
                    }}
                  >
                    No connectors configured
                  </Typography>
                </MenuItem>
              )}
              <Divider />
              <MenuItem
                onClick={() => {
                  handlePlusClose();
                  router.push(paths.dashboard.gateway.connectors);
                }}
                sx={{ gap: 1.5, py: 1 }}
              >
                <Iconify
                  icon="solar:settings-linear"
                  width={14}
                  sx={{ color: "text.secondary" }}
                />
                <Typography sx={{ fontSize: 11 }}>Manage connectors</Typography>
              </MenuItem>
            </Menu>
          </Box>

          {isStreaming ? (
            <IconButton
              size="small"
              onClick={onStop}
              title="Stop"
              sx={{
                bgcolor: "error.main",
                color: "error.contrastText",
                "&:hover": {
                  bgcolor: "error.dark",
                },
              }}
            >
              <Iconify icon="solar:stop-linear" width={14} />
            </IconButton>
          ) : (
            <IconButton
              size="small"
              onClick={handleSend}
              disabled={!text.trim() && attachedFiles.length === 0}
              title="Send"
              sx={{
                bgcolor:
                  text.trim() || attachedFiles.length > 0
                    ? "text.primary"
                    : "transparent",
                color:
                  text.trim() || attachedFiles.length > 0
                    ? "background.paper"
                    : "text.disabled",
                transition: "all 0.15s ease",
                "&:hover": {
                  bgcolor:
                    text.trim() || attachedFiles.length > 0
                      ? "text.secondary"
                      : "transparent",
                },
                "&.Mui-disabled": {
                  color: "text.disabled",
                },
              }}
            >
              <Iconify icon="solar:arrow-up-linear" width={18} />
            </IconButton>
          )}
        </Box>
      </Box>

      <Typography
        variant="caption"
        sx={{
          display: "block",
          textAlign: "center",
          mt: 0.5,
          mb: 0.5,
          fontSize: 11,
          color: "text.disabled",
          userSelect: "none",
        }}
      >
        AI can make mistakes. Check important info.
      </Typography>
    </Box>
  );
}

ChatInput.propTypes = {
  onSend: PropTypes.func,
  onStop: PropTypes.func,
  store: PropTypes.func,
};
