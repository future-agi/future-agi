import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  IconButton,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import { useConnectedAgents } from "../store";
import { improverSessionFor, useIntegrations } from "../_mock/integrations";
import { ATTEMPT_BUDGET, coderStatusOf } from "../_mock/improverAttempts";
import { candidateRouteOf } from "../_mock/candidateRoute";
import { improvementRowsOf } from "./improvementRows";
import StatusPill from "./ImprovementStatusPill";
import ImproverAttempts from "../run/fixmyagent/ImproverAttempts";
import OmegaHandoff from "../run/OmegaHandoff";

/**
 * A change Future AGI checks: either "Verify a change" (the user's own
 * version, run on the environment against a baseline) or a coding agent's
 * submissions. There's no search of ours to show: each version checked is a
 * candidate, listed as on Flow A's Candidates tab, and — once one passes —
 * the same next steps as any change that ships. Charged like a run, up to
 * 4 candidates.
 */
export default function CodingAgentImprovementView({
  env,
  envState,
  record,
  patch,
  onBack,
  backLabel,
  handoff,
}) {
  const { agents, state: simState } = useConnectedAgents();
  const { prs, improverSessions } = useIntegrations();
  const session = useMemo(
    () => improverSessionFor(env.id, record.id, { improverSessions }),
    [env.id, record.id, improverSessions],
  );
  const tier = candidateRouteOf(envState?.agent).tier;

  /* Candidates arrive over time — re-read while the agent is still working. */
  const [now, setNow] = useState(() => Date.now());
  const coder = coderStatusOf(record, env.id, {
    now,
    surface: env.surface,
    tier,
  });
  useEffect(() => {
    if (coder.key !== "running") return undefined;
    const t = setInterval(() => setNow(Date.now()), 2000);
    return () => clearInterval(t);
  }, [coder.key]);

  const row = useMemo(
    () =>
      improvementRowsOf({ state: simState, agents, prs, now }).find(
        (r) => r.envId === env.id && r.recordId === record.id,
      ) || null,
    [simState, agents, prs, now, env.id, record.id],
  );
  const accepted = coder.attempt || null;
  /* A "Verify a change" record carries what it checks against. */
  const verify = record.kind === "verify" ? record.verify || {} : null;
  const navigate = useNavigate();
  const issueId = record.trigger?.issueId || null;

  return (
    <Box
      sx={{
        height: "100%",
        overflow: "auto",
        p: 2,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* The same header as every Epoch page (25 Nov): back, crumb, name,
          state; under it only the versions — the rest on hover. */}
      <Box sx={{ mb: 2, flexShrink: 0 }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ minWidth: 0 }}
        >
          <Tooltip arrow title={`Back to ${backLabel}`}>
            <IconButton
              size="small"
              onClick={onBack}
              aria-label={`Back to ${backLabel}`}
              sx={{ ml: -0.75 }}
            >
              <Iconify icon="solar:arrow-left-linear" width={16} />
            </IconButton>
          </Tooltip>
          {[
            {
              label: env.name,
              to: paths.dashboard.simulate.environmentDetail(env.id),
            },
            {
              label: "Epochs",
              to: `${paths.dashboard.simulate.environmentDetail(env.id)}/improvements`,
            },
          ].map((c) => (
            <Stack
              key={c.label}
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ minWidth: 0 }}
            >
              <Link
                component="button"
                type="button"
                underline="hover"
                onClick={() => navigate(c.to)}
                noWrap
                sx={{
                  typography: "s2",
                  color: "text.tertiary",
                  "&:hover": { color: "text.primary" },
                }}
              >
                {c.label}
              </Link>
              <Typography
                component="span"
                sx={{ typography: "s2", color: "text.disabled" }}
              >
                /
              </Typography>
            </Stack>
          ))}
          <Typography
            noWrap
            sx={{ fontSize: 16, lineHeight: "24px", fontWeight: 600 }}
          >
            {row?.name || record.name}
          </Typography>
          <StatusPill ending={row?.status} headline={row?.headline} />
        </Stack>
        <Tooltip
          arrow
          placement="bottom-start"
          title={[
            row?.identity?.match(/scenarios v\d+$/)?.[0],
            (issueId || row?.trigger?.label) &&
              `From ${issueId || row?.trigger?.label}`,
            `${record.id}, the same in the CLI and API`,
          ]
            .filter(Boolean)
            .join(" · ")}
        >
          <Typography
            noWrap
            sx={{
              typography: "s2",
              color: "text.subtitle",
              pl: 4.5,
              width: "fit-content",
              maxWidth: "100%",
            }}
          >
            {verify
              ? `${verify.versionLabel} against ${verify.baseLabel} · charged like a run`
              : row?.identity
                ? row.identity
                    .replace(" × ", " · ")
                    .replace(/ · scenarios v\d+$/, "")
                : record.id}
          </Typography>
        </Tooltip>
      </Box>

      {/* ── what is being checked, and against what ── */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          mb: 2,
          "& > * + *": { borderTop: "1px solid", borderColor: "divider" },
        }}
      >
        {(verify
          ? [
              ["Checking", verify.versionLabel],
              ["Compared with", verify.baseLabel],
              ["What runs", verify.whatRuns],
              ["Cost", `Charged like a run · ${verify.costLabel}`],
            ]
          : [
              [
                "Checking",
                `${coder.improver} sends versions; Future AGI checks each one as a candidate`,
              ],
              [
                "Limit",
                `${ATTEMPT_BUDGET} candidates allowed${record.reproduce?.total ? ` · reproduced on ${record.reproduce.reproduced || 0} of ${record.reproduce.total}` : ""}`,
              ],
              ["Cost", "Charged like a run"],
            ]
        ).map(([k, v]) => (
          <Stack key={k} direction="row" spacing={2} sx={{ px: 2, py: 0.875 }}>
            <Typography
              sx={{ typography: "s2", color: "text.tertiary", width: 120 }}
            >
              {k}
            </Typography>
            <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
              {v}
            </Typography>
          </Stack>
        ))}
      </Box>

      {/* ── each candidate, with its result ── */}
      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        {session ? (
          <ImproverAttempts
            record={record}
            env={env}
            envState={envState}
            session={session}
            name={row?.name || record.name}
            searchSpent={0}
          />
        ) : (
          <Typography
            sx={{ px: 2, py: 2, typography: "s2", color: "text.subtitle" }}
          >
            {verify
              ? "Waiting for the first version to check."
              : `Waiting for ${coder.improver} to send a version.`}
          </Typography>
        )}
      </Box>

      {/* ── accepted: the same next steps as any change that ships ── */}
      {accepted && (
        <Box sx={{ mt: 3 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            What happens next
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.subtitle", mb: 1 }}>
            {
              "Nothing goes live from here — it's released when someone makes it live where the agent runs."
            }
          </Typography>
          <OmegaHandoff
            env={env}
            envState={envState}
            patch={patch}
            included={[
              {
                id: accepted.id,
                kind: "System prompt",
                title: accepted.title,
                diff: [],
              },
            ]}
            projected={accepted.score}
            projectedOn="the scenarios it was shown"
            current={accepted.before}
            willFix={
              accepted.visible.filter((x) => x.outcome === "fixed").length
            }
            handoffKey={handoff?.key}
            landedVersion={handoff?.landedVersion}
            provenance={handoff?.provenance}
            onLand={handoff?.onLand}
            onRerun={handoff?.onRerun}
          />
        </Box>
      )}
    </Box>
  );
}

CodingAgentImprovementView.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object,
  record: PropTypes.object.isRequired,
  patch: PropTypes.func,
  onBack: PropTypes.func,
  backLabel: PropTypes.string,
  handoff: PropTypes.object,
};
