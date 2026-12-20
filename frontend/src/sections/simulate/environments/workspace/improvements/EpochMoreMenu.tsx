import { type MouseEvent, useState } from "react";
import {
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import type {
  AgentFixRunApi,
  AgentFixRunDetailApi,
} from "src/generated/api-contracts/api.schemas";
import { copyToClipboard } from "src/utils/copyToClipboard";
import {
  FIX_LIVE_STATES,
  fetchCandidatePatch,
  fixErrorOf,
  patchFileName,
  useSetFixRunDisposition,
} from "src/api/simulate-environments/fixRuns";
import {
  isOutsideAttempt,
  useCodingAgentAttemptsEnabled,
} from "src/api/simulate-environments/codingAgent";

import useSimulationAccess from "../../hooks/useSimulationAccess";

import { downloadText } from "./downloadText";
import {
  candidateNumber,
  fixName,
  isReadyToShip,
  isShipped,
  winnerOf,
} from "./fixRunView";
import useCopyForCodingAgent from "./useCopyForCodingAgent";

type EpochLike = AgentFixRunApi | AgentFixRunDetailApi;

const exportFileName = (fix: EpochLike) =>
  `${fixName(fix).toLowerCase().replace(/\s+/g, "-")}.json`;

function isAlreadyShipped(fix: EpochLike): boolean {
  const winner = winnerOf(fix);
  return Boolean(winner && (winner.pull_request_url || isShipped(fix, winner)));
}

function useDispositionMenuItems(fix: EpochLike, onDone: () => void) {
  const { canRun } = useSimulationAccess();
  const disposition = useSetFixRunDisposition(fix);
  const live = FIX_LIVE_STATES.has(fix.state ?? "");
  const shipped = isAlreadyShipped(fix);
  const closedAs = fix.closed_as ?? null;

  const update = (next: "superseded" | "dismissed" | null, label: string) => {
    onDone();
    disposition.mutate(next, {
      onSuccess: () => {
        enqueueSnackbar(label, { variant: "success" });
      },
      onError: (err) => {
        enqueueSnackbar(
          fixErrorOf(err).message || "Could not update this epoch",
          { variant: "error" },
        );
      },
    });
  };

  if (closedAs) {
    return [
      {
        label: "Reopen epoch",
        hint: !canRun ? "Requires Member role" : "Restores the original ending",
        icon: "solar:restart-linear",
        onClick: () => update(null, "Epoch reopened"),
        disabled: !canRun || live || disposition.isPending,
      },
    ];
  }

  const blockedHint = !canRun
    ? "Requires Member role"
    : live
      ? "Wait until this epoch finishes"
      : shipped
        ? "Already shipped"
        : null;

  return [
    {
      label: "Mark superseded",
      hint: blockedHint || "Replaced by a newer change or epoch",
      icon: "solar:history-linear",
      onClick: () => update("superseded", "Marked superseded"),
      disabled: Boolean(blockedHint) || disposition.isPending,
    },
    {
      label: "Dismiss",
      hint: blockedHint || "Hide without shipping; can be reopened",
      icon: "solar:close-circle-linear",
      onClick: () => update("dismissed", "Epoch dismissed"),
      disabled: Boolean(blockedHint) || disposition.isPending,
    },
  ];
}

function EpochRowMenuPopover({
  fix,
  anchor,
  onClose,
}: {
  fix: AgentFixRunApi;
  anchor: HTMLElement | null;
  onClose: () => void;
}) {
  const dispositionItems = useDispositionMenuItems(fix, onClose);
  return (
    <Menu
      anchorEl={anchor}
      open={Boolean(anchor)}
      onClose={onClose}
      onClick={(e) => e.stopPropagation()}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
    >
      {dispositionItems.map((it) => (
        <MenuItem key={it.label} onClick={it.onClick} disabled={it.disabled}>
          <ListItemIcon sx={{ minWidth: 28 }}>
            <Iconify icon={it.icon} width={16} />
          </ListItemIcon>
          <ListItemText primary={it.label} secondary={it.hint} />
        </MenuItem>
      ))}
    </Menu>
  );
}

// Compact ⋯ row menu for the Epochs lists (Env Epochs tab and global Epochs page).
// Lazy-mounts on first open and stays mounted after close so mutation callbacks
// (success/error toasts) settle reliably even after the popover closes.
export function EpochRowMenu({ fix }: { fix: AgentFixRunApi }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [mounted, setMounted] = useState(false);
  const close = () => setAnchor(null);

  const openMenu = (e: MouseEvent<HTMLElement>) => {
    e.stopPropagation();
    setMounted(true);
    setAnchor(e.currentTarget);
  };

  return (
    <>
      <IconButton
        size="small"
        aria-label={`More actions for ${fixName(fix)}`}
        data-testid={`epoch-row-menu-${fix.id}`}
        onClick={openMenu}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      {mounted && (
        <EpochRowMenuPopover fix={fix} anchor={anchor} onClose={close} />
      )}
    </>
  );
}

// The design's ⋯ on the epoch page (EpochMoreMenu): everything that is not the
// page's one primary. An action that does not apply is disabled, not hidden.
export default function EpochMoreMenu({
  fix,
  onOpenLogs,
}: {
  fix: AgentFixRunDetailApi;
  onOpenLogs?: () => void;
}) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const winner = isReadyToShip(fix) ? winnerOf(fix) : null;
  const winnerNum = winner
    ? candidateNumber(winner, fix.candidates)
    : undefined;
  const close = () => setAnchor(null);
  const codingAgent = useCodingAgentAttemptsEnabled() && isOutsideAttempt(fix);
  const brief = useCopyForCodingAgent(fix.source_run_id);
  const dispositionItems = useDispositionMenuItems(fix, close);

  const copyId = async () => {
    close();
    const copied = await copyToClipboard(fix.id);
    enqueueSnackbar(
      copied ? "Epoch ID copied" : "Could not copy the epoch ID",
      {
        variant: copied ? "success" : "error",
      },
    );
  };
  const downloadPatch = async () => {
    close();
    // The item is disabled without a winner.
    if (!winner) return;
    try {
      const patch = await fetchCandidatePatch(fix.id, winner.id);
      downloadText(patchFileName(fix.id, winner.attempt), patch);
    } catch {
      enqueueSnackbar("Could not download the patch. Try again.", {
        variant: "error",
      });
    }
  };
  const exportEpoch = () => {
    close();
    downloadText(
      exportFileName(fix),
      JSON.stringify(fix, null, 2),
      "application/json",
    );
  };

  const copyForCodingAgent = () => {
    close();
    brief.copy();
  };

  const items = [
    ...(onOpenLogs
      ? [
          {
            label: "Logs",
            hint: "What the engine did in its sandbox.",
            icon: "solar:document-text-linear",
            onClick: () => {
              close();
              onOpenLogs();
            },
            disabled: false,
          },
        ]
      : []),
    ...(codingAgent
      ? [
          {
            label: "Copy for coding agent",
            hint: fix.source_run_id
              ? "A prompt for Claude Code, Cursor or Codex to fix this run"
              : "Only an epoch started from a run has a brief to copy",
            icon: "solar:clipboard-text-linear",
            onClick: copyForCodingAgent,
            disabled: !fix.source_run_id,
          },
        ]
      : []),
    {
      label: "Copy epoch ID",
      hint: "To quote it to support or in the API",
      icon: "solar:copy-linear",
      onClick: copyId,
    },
    {
      label: "Download patch",
      hint: winner
        ? `Candidate ${winnerNum}'s change, to apply by hand`
        : "Only an epoch with a winner has a change to download",
      icon: "solar:download-minimalistic-linear",
      onClick: downloadPatch,
      disabled: !winner,
    },
    {
      label: "Export epoch",
      hint: "Everything this epoch recorded, as a JSON file",
      icon: "solar:export-linear",
      onClick: exportEpoch,
    },
  ];

  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        onClick={(e) => setAnchor(e.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {items.map((it) => (
          <MenuItem key={it.label} onClick={it.onClick} disabled={it.disabled}>
            <ListItemIcon sx={{ minWidth: 28 }}>
              <Iconify icon={it.icon} width={16} />
            </ListItemIcon>
            <ListItemText primary={it.label} secondary={it.hint} />
          </MenuItem>
        ))}
        <Divider sx={{ my: 0.5 }} />
        {dispositionItems.map((it) => (
          <MenuItem key={it.label} onClick={it.onClick} disabled={it.disabled}>
            <ListItemIcon sx={{ minWidth: 28 }}>
              <Iconify icon={it.icon} width={16} />
            </ListItemIcon>
            <ListItemText primary={it.label} secondary={it.hint} />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
