import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ROW_HEIGHT } from "src/theme/sizes";
import SectionCard from "../../components/SectionCard";
import MockBadge from "../../components/MockBadge";
import OriginChip from "../../components/OriginChip";
import { ENV_SHAPE, OVERVIEW_COPY, ruleRowsFor } from "./overview.constants";
import { MoreToggle } from "./OverviewPrimitives";

const MONO = "ui-monospace, Menlo, monospace";
const USE_CASES_SHOWN = 6;

// Tools declared by the connected agent, with the arguments each really takes.
// Before an agent connects the world has no tool inventory, so a slim empty row
// stands in — its "Connect agent" affordance is deferred (there is no agent tab
// yet), so it renders disabled.
export function ToolsCard({ env, agentConnected }) {
  const tools = env.tools || [];
  return (
    <SectionCard
      dense
      title={OVERVIEW_COPY.toolsTitle}
      subtitle={
        agentConnected
          ? OVERVIEW_COPY.toolsConnected(tools.length)
          : OVERVIEW_COPY.toolsDisconnected
      }
    >
      {!agentConnected ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ p: 1.5 }}
        >
          <Iconify
            icon="solar:settings-minimalistic-linear"
            width={16}
            sx={{ color: "text.subtitle", flexShrink: 0 }}
          />
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
            >
              {OVERVIEW_COPY.noToolsTitle}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {OVERVIEW_COPY.noToolsBody}
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled
            aria-label={OVERVIEW_COPY.connectAgent}
          >
            {OVERVIEW_COPY.connectAgent}
          </Button>
        </Stack>
      ) : (
        <Stack
          divider={
            <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
          }
          sx={{ maxHeight: 360, overflowY: "auto" }}
        >
          {tools.map((t) => (
            <Stack
              key={t.name}
              direction="row"
              alignItems="center"
              spacing={2}
              sx={{ px: 1.5, minHeight: ROW_HEIGHT.twoLine }}
            >
              <Box flex={1} minWidth={0}>
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: "fontWeightRegular",
                    fontFamily: MONO,
                  }}
                >
                  {t.name}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.subtitle" }}
                >
                  {t.desc}
                </Typography>
              </Box>
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  flexShrink: 0,
                  fontFamily: MONO,
                }}
              >
                {t.args?.length ? t.args.join(", ") : OVERVIEW_COPY.noArguments}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
    </SectionCard>
  );
}
ToolsCard.propTypes = {
  env: ENV_SHAPE.isRequired,
  agentConnected: PropTypes.bool,
};

export function HardRulesCard({ env }) {
  const rules = ruleRowsFor(env);
  return (
    <SectionCard
      dense
      title={OVERVIEW_COPY.hardRulesTitle}
      subtitle={OVERVIEW_COPY.hardRulesSubtitle}
      action={env.provenance?.rules === "mock" ? <MockBadge /> : null}
    >
      <Stack sx={{ p: 1.5 }} spacing={1.25}>
        {rules.length === 0 && (
          <Stack direction="row" alignItems="center" spacing={1.25}>
            <Iconify
              icon="solar:shield-check-linear"
              width={15}
              sx={{ color: "text.subtitle", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
              {OVERVIEW_COPY.noRules}
            </Typography>
          </Stack>
        )}
        {rules.map((r) => (
          <Stack
            key={r.id}
            direction="row"
            spacing={1.25}
            alignItems="flex-start"
          >
            <Iconify
              icon="solar:shield-check-linear"
              width={15}
              sx={{ color: "text.subtitle", flexShrink: 0, mt: "1px" }}
            />
            <Typography
              sx={{
                typography: "s1",
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {r.subject}
            </Typography>
            {r.origin && (
              <OriginChip
                origin={r.origin.kind}
                file={r.origin.path || r.origin.field}
                line={r.origin.line}
              />
            )}
          </Stack>
        ))}
      </Stack>
    </SectionCard>
  );
}
HardRulesCard.propTypes = { env: ENV_SHAPE.isRequired };

// What the environment is actually for.
function UseCaseRow({ text }) {
  return (
    <Stack direction="row" spacing={1.25} alignItems="flex-start">
      <Box
        sx={{
          width: 4,
          height: 4,
          borderRadius: "50%",
          bgcolor: "text.tertiary",
          flexShrink: 0,
          mt: "7px",
        }}
      />
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {text}
      </Typography>
    </Stack>
  );
}
UseCaseRow.propTypes = { text: PropTypes.string.isRequired };

export function UseCasesCard({ useCases }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  if (!useCases?.length) return null;
  const rest = useCases.slice(USE_CASES_SHOWN);
  return (
    <SectionCard dense title={OVERVIEW_COPY.useCasesTitle}>
      <Box sx={{ p: 1.5 }}>
        <Stack spacing={1}>
          {useCases.slice(0, USE_CASES_SHOWN).map((u) => (
            <UseCaseRow key={u} text={u} />
          ))}
        </Stack>
        {rest.length > 0 && (
          <>
            <Collapse
              in={open}
              timeout={reduceMotion ? 0 : "auto"}
              unmountOnExit
            >
              <Stack spacing={1} sx={{ pt: 1 }}>
                {rest.map((u) => (
                  <UseCaseRow key={u} text={u} />
                ))}
              </Stack>
            </Collapse>
            <MoreToggle
              open={open}
              count={rest.length}
              onToggle={() => setOpen((was) => !was)}
              sx={{ mt: 1, ml: 1.75, typography: "s2" }}
            />
          </>
        )}
      </Box>
    </SectionCard>
  );
}
UseCasesCard.propTypes = {
  useCases: PropTypes.arrayOf(PropTypes.string),
};

// Facts changed after reading the source, each with its stated reason.
export function AmendmentsCard({ amendments }) {
  return (
    <SectionCard dense title={OVERVIEW_COPY.amendmentsTitle}>
      <Stack sx={{ p: 1.5 }} spacing={1.25}>
        {(amendments || []).map((a) => (
          <Box
            key={a.subject}
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography
              sx={{ typography: "s2", fontWeight: 500, fontFamily: MONO }}
            >
              {a.subject}
            </Typography>
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {a.note}
            </Typography>
          </Box>
        ))}
      </Stack>
    </SectionCard>
  );
}
AmendmentsCard.propTypes = {
  amendments: PropTypes.arrayOf(
    PropTypes.shape({ subject: PropTypes.string, note: PropTypes.string }),
  ),
};
