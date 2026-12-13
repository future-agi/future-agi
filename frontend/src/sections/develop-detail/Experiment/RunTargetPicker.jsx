import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  InputAdornment,
  MenuItem,
  Popover,
  Skeleton,
  Stack,
  TextField,
  Typography,
  IconButton,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { usePromptExecutions } from "src/api/develop/prompt";
import { useDebounce } from "src/hooks/use-debounce";
import { useGetListOfAgents } from "src/api/experiment/use-get-agents";
import { paths } from "src/routes/paths";
import { PLAYGROUND_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { PROMPT_CONFIG_TYPE } from "./constants";
import { popoverPlacement, scrollBoundsOf } from "./popoverPlacement";
import { closeOnScrim, drawerOf, panelPopoverProps } from "./drawerPanel";

// Estimated heights for the placement (search box, one two-line item).
const SEARCH_H = 46;
const ITEM_H = 54;

// An empty catalogue says where to make one (FR-EXPERIMENTS-01). The page
// opens in a new tab so the open experiment draft is kept; Refresh list then
// reads the catalogue again and the new item is picked here.
// JRN-EXP-NO-PROMPT-DEADEND: when the wizard can take a prompt written in
// place (`onWrite`), that comes first; Prompts stays one click away.
const WRITE_COPY = {
  hint: "Write one here without leaving this experiment. It's saved to Prompts.",
  write: "Write a prompt here",
  open: "Open Prompts",
};
const COPY = {
  prompt: {
    empty: "No saved prompts",
    hint: "Create and save one in Prompts, then refresh this list. It opens in a new tab, so this experiment stays open.",
    href: paths.dashboard.workbench,
    create: "Create a prompt",
    failed: "Couldn't load your prompts.",
  },
  agent: {
    empty: "No saved agents",
    hint: "Build and save one in Agent Playground, then refresh this list. It opens in a new tab, so this experiment stays open.",
    href: PLAYGROUND_AGENTS_PATH,
    create: "Create an agent",
    failed: "Couldn't load your agents.",
  },
};

/**
 * Picks one saved prompt or agent graph for a new run card (`+ Add run →
 * Prompt / Agent`). One click adds the run; versions and models are chosen
 * on the card. In the New experiment drawer it opens as a titled sheet that
 * rises over the dimmed drawer, as tall as its list (Back and Close, its own
 * scroll, focus in and back); on a phone it is a bottom sheet; with no drawer
 * around it, a popover below the card when it
 * fits, else above, its list scrolling inside a capped height. The owner closes it on a failed
 * Next (ConfigureStepLLM `failedNext`), so errors never sit behind it.
 * A failed read shows an error with Retry, never the empty-catalogue copy.
 * With `onWrite`, the Prompt picker always offers `Write a prompt here`
 * (above the saved list, or as the main action of an empty catalogue), which
 * hands the run to the wizard (FirstPromptComposer) and closes.
 */
const RunTargetPicker = ({ anchorEl, type, onPick, onClose, onWrite }) => {
  const open = Boolean(anchorEl);
  const [search, setSearch] = useState("");
  const q = useDebounce(search, 300);
  const isPrompt = type === PROMPT_CONFIG_TYPE.PROMPT;
  const canWrite = isPrompt && typeof onWrite === "function";
  const prompts = usePromptExecutions(open && isPrompt, q, "chat");
  const agents = useGetListOfAgents(open && !isPrompt, q, [], false);
  const query = isPrompt ? prompts : agents;
  const copy = isPrompt ? COPY.prompt : COPY.agent;

  const items = useMemo(() => {
    const pages = query.data?.pages ?? [];
    return pages.flatMap((p) =>
      isPrompt ? p?.results ?? [] : p?.graphs ?? p?.results ?? [],
    );
  }, [query.data, isPrompt]);

  const close = () => {
    setSearch("");
    onClose?.();
  };

  // Room inside the drawer body, measured from the anchor at open and again
  // when the list length changes (MUI re-positions through `action`).
  const action = useRef(null);
  const failed = !query.isPending && query.isError && items.length === 0;
  // The empty-catalogue guide (copy and two actions) needs about three
  // rows of room, or its actions would scroll out of the capped list; the
  // Write a prompt action takes one more.
  const guide = !query.isPending && !failed && items.length === 0 && !search;
  const guideRows = canWrite ? 4 : 3;
  const writeRow = canWrite && !guide;
  const count =
    (query.isPending ? 3 : guide ? guideRows : Math.max(1, items.length)) +
    (writeRow ? 1 : 0);
  const fit = useMemo(() => {
    if (!anchorEl?.getBoundingClientRect) return null;
    return popoverPlacement(
      anchorEl.getBoundingClientRect(),
      scrollBoundsOf(anchorEl),
      SEARCH_H + count * ITEM_H + 8,
    );
  }, [anchorEl, count]);
  const above = fit?.place === "above";
  // At phone width the list opens as a full-width bottom sheet, never a
  // 300 px popover that runs off the screen edge or over the drawer content.
  const phone = useMediaQuery("(max-width:599.95px)");
  // Inside the drawer (not on a phone) it is a sheet over the drawer body.
  // The drawer is kept while the panel closes, so it leaves where it opened.
  const drawerRef = useRef(null);
  if (open) drawerRef.current = phone ? null : drawerOf(anchorEl);
  const drawer = drawerRef.current;
  const panel = panelPopoverProps(drawer);
  useEffect(() => {
    if (open && !drawer) action.current?.updatePosition?.();
  }, [open, drawer, count, fit?.maxHeight]);
  // On a phone the sheet covers the lower part of the screen: bring the tapped
  // control to the top so it stays visible above the sheet.
  useEffect(() => {
    if (open && phone) anchorEl?.scrollIntoView?.({ block: "start" });
  }, [open, phone, anchorEl]);

  return (
    <Popover
      open={open}
      anchorEl={phone || drawer ? undefined : anchorEl}
      anchorReference={drawer ? "none" : phone ? "anchorPosition" : "anchorEl"}
      {...(drawer
        ? {
            container: panel.container,
            hideBackdrop: panel.hideBackdrop,
            disableScrollLock: panel.disableScrollLock,
          }
        : {})}
      anchorPosition={
        phone
          ? {
              top: typeof window === "undefined" ? 800 : window.innerHeight,
              left: 0,
            }
          : undefined
      }
      marginThreshold={phone ? 0 : 16}
      onClose={close}
      // A click on the dimmed drawer around the sheet closes it.
      onClick={drawer ? closeOnScrim(close) : undefined}
      action={action}
      anchorOrigin={
        phone
          ? { vertical: "bottom", horizontal: "left" }
          : { vertical: above ? "top" : "bottom", horizontal: "left" }
      }
      transformOrigin={
        phone
          ? { vertical: "bottom", horizontal: "left" }
          : { vertical: above ? "bottom" : "top", horizontal: "left" }
      }
      disableAutoFocus={!drawer}
      data-testid={phone ? "run-target-sheet" : undefined}
      // Its own layer, one above modal level so it clears the drawer it was
      // opened from (a drawer can be hosted at modal level).
      sx={drawer ? panel.sx : { zIndex: (t) => t.zIndex.modal + 1 }}
      slotProps={{
        // The page behind is dimmed (not just blocked): on a wide screen the
        // tiles under the list are not read as live, on a phone it is a sheet.
        // Through the root, as Popover sets its own invisible backdrop there.
        root: {
          slotProps: {
            backdrop: {
              invisible: false,
              sx: {
                bgcolor: phone ? "rgba(9, 9, 11, 0.4)" : "rgba(9, 9, 11, 0.2)",
              },
            },
          },
        },
        paper: {
          "data-testid": "run-target-picker",
          sx: drawer
            ? panel.paperSx
            : phone
              ? {
                  width: "100%",
                  maxWidth: "100%",
                  maxHeight: "75vh",
                  display: "flex",
                  flexDirection: "column",
                  border: "1px solid",
                  borderColor: "divider",
                  borderBottom: 0,
                  borderRadius: "12px 12px 0 0",
                }
              : {
                  mt: above ? -0.5 : 0.5,
                  width: 300,
                  maxWidth: "calc(100vw - 16px)",
                  maxHeight: fit?.maxHeight ?? 360,
                  display: "flex",
                  flexDirection: "column",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                },
        },
      }}
    >
      {phone || drawer ? (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{ px: 1.5, pt: 1, flexShrink: 0 }}
        >
          {drawer ? (
            // Back to the experiment: the sheet closes and the drawer is as
            // it was.
            <Button
              size="small"
              onClick={close}
              data-testid="run-target-back"
              startIcon={<Iconify icon="solar:alt-arrow-left-linear" width={18} />}
              sx={{ flexShrink: 0, ml: -0.75, color: "text.secondary" }}
            >
              Back
            </Button>
          ) : null}
          <Typography
            component="h2"
            typography="s1"
            fontWeight="fontWeightSemiBold"
            noWrap
            sx={{ flex: 1, minWidth: 0 }}
          >
            {isPrompt ? "Choose a prompt" : "Choose an agent"}
          </Typography>
          <IconButton size="small" aria-label="Close" onClick={close}>
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>
      ) : null}
      {/* One gutter for the title, search and rows. */}
      <Box sx={{ px: 1.5, pt: 1, pb: 0.5, flexShrink: 0 }}>
        <TextField
          fullWidth
          autoFocus
          size="small"
          placeholder={isPrompt ? "Search prompts" : "Search agents"}
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={16}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
          sx={{ "& .MuiOutlinedInput-root": { fontSize: 13, height: 30 } }}
        />
      </Box>
      <Box
        sx={{ flex: 1, minHeight: 0, overflowY: "auto", py: 0.5 }}
        onScroll={(e) => {
          const el = e.currentTarget;
          if (
            el.scrollTop + el.clientHeight >= el.scrollHeight - 5 &&
            query.hasNextPage &&
            !query.isFetchingNextPage
          )
            query.fetchNextPage();
        }}
      >
        {writeRow ? (
          <Box sx={{ px: 1.5, pb: 0.5 }}>
            <Button
              fullWidth
              size="small"
              variant="outlined"
              color="primary"
              data-testid="run-target-write"
              startIcon={
                <Iconify icon="solar:pen-new-square-linear" width={14} />
              }
              onClick={() => {
                onWrite();
                close();
              }}
              sx={{ justifyContent: "flex-start", typography: "s2" }}
            >
              {WRITE_COPY.write}
            </Button>
          </Box>
        ) : null}
        {query.isPending ? (
          [0, 1, 2].map((i) => (
            <Box key={i} sx={{ px: 1.5, py: 0.75 }}>
              <Skeleton
                variant="rectangular"
                height={18}
                width="100%"
                sx={{
                  // One step from the surface in both themes, as the list skeletons.
                  bgcolor: (theme) =>
                    theme.palette.mode === "dark"
                      ? theme.palette.grey[700]
                      : theme.palette.grey[200],
                }}
              />
            </Box>
          ))
        ) : failed ? (
          <Alert
            severity="error"
            action={
              <Button
                color="inherit"
                size="small"
                disabled={Boolean(query.isFetching)}
                onClick={() => query.refetch?.()}
              >
                Retry
              </Button>
            }
            sx={{ mx: 1, my: 0.5 }}
          >
            {copy.failed}
          </Alert>
        ) : guide ? (
          <Box sx={{ px: 1.5, py: 1 }}>
            <Typography typography="s2" fontWeight="fontWeightMedium">
              {copy.empty}
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ mt: 0.25 }}
            >
              {canWrite ? WRITE_COPY.hint : copy.hint}
            </Typography>
            {canWrite ? (
              <Button
                size="small"
                variant="contained"
                color="primary"
                data-testid="run-target-write"
                startIcon={
                  <Iconify icon="solar:pen-new-square-linear" width={14} />
                }
                onClick={() => {
                  onWrite();
                  close();
                }}
                sx={{ mt: 1 }}
              >
                {WRITE_COPY.write}
              </Button>
            ) : null}
            <Stack
              direction="row"
              alignItems="center"
              flexWrap="wrap"
              gap={0.5}
              sx={{ mt: 0.75 }}
            >
              <Button
                size="small"
                href={copy.href}
                target="_blank"
                rel="noopener noreferrer"
                endIcon={<Iconify icon="solar:arrow-right-up-linear" width={14} />}
                sx={{ color: "status.info.fg", typography: "s2" }}
              >
                {canWrite ? WRITE_COPY.open : copy.create}
              </Button>
              <Button
                size="small"
                color="inherit"
                disabled={Boolean(query.isFetching)}
                onClick={() => query.refetch?.()}
                startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                sx={{ typography: "s2" }}
              >
                {query.isFetching ? "Refreshing…" : "Refresh list"}
              </Button>
            </Stack>
          </Box>
        ) : items.length === 0 ? (
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ px: 1.5, py: 1 }}
          >
            No matches
          </Typography>
        ) : (
          items.map((item) => (
            <MenuItem
              key={item.id}
              dense
              onClick={() => {
                onPick(item);
                close();
              }}
              sx={{ px: 1.5, py: 0.75, gap: 1, alignItems: "flex-start" }}
            >
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography
                  typography="s1"
                  fontWeight="fontWeightMedium"
                  noWrap
                >
                  {item.name}
                </Typography>
                <Typography typography="s3" color="text.secondary" noWrap>
                  {isPrompt
                    ? ["Prompt", item.model ?? item.model_detail?.model_name]
                        .filter(Boolean)
                        .join(" · ")
                    : [
                        `${item.node_count ?? 0} nodes`,
                        item.active_version_number != null &&
                          `active v${item.active_version_number}`,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                </Typography>
              </Box>
            </MenuItem>
          ))
        )}
      </Box>
    </Popover>
  );
};

RunTargetPicker.propTypes = {
  anchorEl: PropTypes.any,
  type: PropTypes.oneOf(["prompt", "agent"]),
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func,
  onWrite: PropTypes.func,
};

export default RunTargetPicker;
