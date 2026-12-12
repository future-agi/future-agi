import { useEffect, useId, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  Divider,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import type {
  AgentFixCandidateApi,
  AgentFixRunDetailApi,
} from "src/generated/api-contracts/api.schemas";
import {
  fetchCandidatePatch,
  patchFileName,
} from "src/api/simulate-environments/fixRuns";
import { isVerifyChange } from "src/api/simulate-environments/verifyChange";

import SideDrawer from "../../components/SideDrawer";
import { downloadText } from "./downloadText";
import {
  candidateNumber,
  provenOnTargetsOnly,
  strengthLabel,
} from "./fixRunView";
import { parseDiff } from "./parseDiff";

const num = { fontVariantNumeric: "tabular-nums" };

type AgentWithRepo = NonNullable<AgentFixRunDetailApi["agent"]> & {
  repository?: string | null;
};

type FixWithAgentRepo = Omit<AgentFixRunDetailApi, "agent"> & {
  agent?: AgentWithRepo | null;
};

type CandidateWithWording = AgentFixCandidateApi & {
  wording?: {
    changes?: string | null;
    must_pass?: string | null;
  } | null;
};

interface RowProps {
  label: string;
  icon: string;
  value: string;
}

function DestinationRow({ label, icon, value }: RowProps) {
  return (
    <Stack direction="row" spacing={1.5} alignItems="center">
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          width: 64,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="center"
        sx={{
          minWidth: 0,
          px: 1,
          py: 0.25,
          borderRadius: 0.5,
          bgcolor: "background.neutral",
        }}
      >
        <Iconify
          icon={icon}
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography
          noWrap
          title={value}
          sx={{ typography: "code_sm", color: "text.primary" }}
        >
          {value}
        </Typography>
      </Stack>
    </Stack>
  );
}

interface ChangeSummaryProps {
  fixId: string;
  candidateId: string;
}

function ChangeSummary({ fixId, candidateId }: ChangeSummaryProps) {
  // Same key and staleness as the Changes tab, so a patch is read once.
  const { data, isLoading, error } = useQuery({
    queryKey: ["agent-fix-run-patch", fixId, candidateId],
    queryFn: () => fetchCandidatePatch(fixId, candidateId),
    staleTime: Infinity,
    meta: { errorHandled: true },
  });
  if (isLoading) {
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        Reading the change…
      </Typography>
    );
  }
  if (error) {
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        Could not read the change.
      </Typography>
    );
  }
  const files = parseDiff(data);
  if (!files.length) {
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        No file changes.
      </Typography>
    );
  }
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        maxHeight: 280,
        overflowY: "auto",
      }}
    >
      {files.map((f, i) => {
        const added = f.lines.filter(
          (l: { type: string }) => l.type === "add",
        ).length;
        const removed = f.lines.filter(
          (l: { type: string }) => l.type === "remove",
        ).length;
        return (
          <Stack
            key={`${i}-${f.file}`}
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{
              px: 1.5,
              minHeight: 32,
              borderTop: i ? "1px solid" : "none",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon="solar:document-text-linear"
              width={14}
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
            <Typography
              noWrap
              title={f.file}
              sx={{
                typography: "code_md",
                color: "text.primary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {f.file}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: added ? "status.success.fg" : "text.tertiary",
                width: 28,
                textAlign: "right",
                flexShrink: 0,
                ...num,
              }}
            >
              +{added}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: removed ? "status.danger.fg" : "text.tertiary",
                width: 28,
                textAlign: "right",
                flexShrink: 0,
                ...num,
              }}
            >
              −{removed}
            </Typography>
          </Stack>
        );
      })}
    </Box>
  );
}

export interface ShipCandidateDrawerProps {
  fix: FixWithAgentRepo;
  winner: CandidateWithWording;
  open: boolean;
  busy?: boolean;
  onClose: () => void;
  onConfirm: (overrideReason?: string) => void | Promise<void>;
  // Which candidate ships, when more than one can; leads the drawer.
  picker?: ReactNode;
  // The caller's own must-pass override fields (a trial shipped anyway), in
  // place of the drawer's; the caller holds the reason and gates confirm.
  overrideFields?: ReactNode;
  confirmDisabled?: boolean;
}

// Ship drawer: reviews destination, file diff summary, validation caveats,
// optional must-pass override reason, primary ship CTA, and a manual patch
// download fallback ("Or ship it yourself").
export default function ShipCandidateDrawer({
  fix,
  winner,
  open,
  busy = false,
  onClose,
  onConfirm,
  picker = null,
  overrideFields = null,
  confirmDisabled: callerDisabled = false,
}: ShipCandidateDrawerProps) {
  const titleId = useId();
  const [overrideReason, setOverrideReason] = useState("");
  const [downloading, setDownloading] = useState(false);

  useEffect(() => {
    if (open) setOverrideReason("");
  }, [open, winner.id]);

  const verify = isVerifyChange(fix);
  const github = !verify && fix.agent?.kind === "github";
  const strength = strengthLabel(fix);
  const held = provenOnTargetsOnly(fix) ? "nothing was" : "too few cases were";
  const strengthNote = github
    ? `${strength}: it opens as a draft pull request, marked ${strength} in its title and body.`
    : `${strength}: ${held} held back to prove this change.`;

  const needsOverride = Boolean(
    !overrideFields && winner.override?.allowed && !winner.override.at,
  );
  const regressions = winner.override?.regressions ?? [];
  const summaryText = winner.wording?.changes || winner.summary || "";
  const confirmDisabled =
    busy ||
    callerDisabled ||
    (needsOverride && overrideReason.trim().length === 0);
  const candidateNum = candidateNumber(winner, fix.candidates);

  const handleDownloadPatch = async () => {
    if (!fix.id || !winner.id) return;
    setDownloading(true);
    try {
      const patch = await fetchCandidatePatch(fix.id, winner.id);
      downloadText(patchFileName(fix.id, winner.attempt), patch);
    } catch {
      enqueueSnackbar("Could not download the patch. Try again.", {
        variant: "error",
      });
    } finally {
      setDownloading(false);
    }
  };

  return (
    <SideDrawer open={open} onClose={busy ? undefined : onClose} width={560}>
      <Stack
        role="dialog"
        aria-labelledby={titleId}
        data-testid="ship-candidate-drawer"
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography id={titleId} sx={{ typography: "m1", fontWeight: 600 }}>
            {`Ship Candidate ${candidateNum}`}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            {github
              ? `Opens a pull request with Candidate ${candidateNum}'s change on the agent's repository.`
              : `Makes Candidate ${candidateNum}'s version the environment's default.`}
          </Typography>
        </Box>

        <Stack
          spacing={2.5}
          sx={{ px: 2.5, py: 2, flex: 1, minHeight: 0, overflowY: "auto" }}
        >
          {picker}
          <Stack spacing={1}>
            {github ? (
              <>
                {fix.agent?.repository && (
                  <DestinationRow
                    label="Repo"
                    icon="solar:code-square-linear"
                    value={fix.agent.repository}
                  />
                )}
                {fix.agent?.ref && (
                  <DestinationRow
                    label="Into"
                    icon="solar:git-branch-linear"
                    value={fix.agent.ref}
                  />
                )}
              </>
            ) : (
              <DestinationRow
                label="Version"
                icon="solar:layers-minimalistic-linear"
                value={`${fix.agent?.name ?? "Agent"} · v${winner.version_number}`}
              />
            )}
          </Stack>

          {!verify && (
            <Box>
              <Typography sx={{ typography: "m3", fontWeight: 500, mb: 0.75 }}>
                What changes
              </Typography>
              {summaryText && (
                <Typography
                  sx={{ typography: "s1", color: "text.secondary", mb: 1 }}
                >
                  {summaryText}
                </Typography>
              )}
              {open && fix.id && winner.id && (
                <ChangeSummary fixId={fix.id} candidateId={winner.id} />
              )}
            </Box>
          )}

          {strength && (
            <Stack
              direction="row"
              spacing={1}
              alignItems="flex-start"
              sx={{
                p: 1.5,
                borderRadius: 1,
                bgcolor: "status.warning.bg",
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Iconify
                icon="solar:danger-triangle-linear"
                width={16}
                sx={{ color: "status.warning.fg", flexShrink: 0, mt: "1px" }}
              />
              <Typography sx={{ typography: "s1", color: "status.warning.fg" }}>
                {strengthNote}
              </Typography>
            </Stack>
          )}

          {overrideFields}
          {needsOverride && (
            <Stack
              spacing={1.25}
              data-testid="ship-override-section"
              sx={{
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              <Stack direction="row" spacing={1} alignItems="flex-start">
                <Iconify
                  icon="solar:shield-warning-linear"
                  width={16}
                  sx={{ color: "status.warning.fg", flexShrink: 0, mt: "1px" }}
                />
                <Box sx={{ minWidth: 0 }}>
                  <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                    Must-pass override required
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
                  >
                    This candidate failed a must-pass check. Record a reason to
                    ship it anyway.
                  </Typography>
                </Box>
              </Stack>
              {regressions.length > 0 && (
                <Box
                  component="ul"
                  sx={{
                    m: 0,
                    pl: 2.5,
                    typography: "s3",
                    color: "text.secondary",
                  }}
                >
                  {regressions.map((item) => (
                    <li key={item}>{item}</li>
                  ))}
                </Box>
              )}
              <TextField
                fullWidth
                multiline
                minRows={2}
                size="small"
                label="Override reason"
                placeholder="Explain why it is safe to ship this change"
                value={overrideReason}
                onChange={(e) => setOverrideReason(e.target.value)}
                disabled={busy}
                inputProps={{ "aria-label": "Override reason" }}
              />
            </Stack>
          )}

          {!verify && (
            <>
              <Divider />

              <Stack spacing={1} data-testid="ship-yourself-section">
                <Typography sx={{ typography: "m3", fontWeight: 500 }}>
                  Or ship it yourself
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  Download the patch to inspect or apply the change in your own
                  branch.
                </Typography>
                <Box>
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={downloading}
                    onClick={handleDownloadPatch}
                    startIcon={
                      <Iconify
                        icon="solar:download-minimalistic-linear"
                        width={16}
                      />
                    }
                  >
                    {downloading ? "Downloading…" : "Download patch"}
                  </Button>
                </Box>
              </Stack>
            </>
          )}
        </Stack>

        <Stack
          direction="row"
          justifyContent="flex-end"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Button
            size="small"
            onClick={onClose}
            disabled={busy}
            sx={{ color: "text.secondary" }}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={confirmDisabled}
            onClick={() =>
              onConfirm(needsOverride ? overrideReason.trim() : undefined)
            }
          >
            {github ? "Open pull request" : "Make default"}
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}
