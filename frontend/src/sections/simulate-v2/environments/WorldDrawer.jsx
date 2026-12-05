import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tab,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import SideDrawer from "../components/SideDrawer";
import TemplateBuildPanel from "./TemplateBuildPanel";
import WorldPreview from "./WorldPreview";
import WorldRlAccess from "./WorldRlAccess";
import { isRlEnv } from "../_mock/release";
import WorldParity from "./WorldParity";
import { QuietTag } from "./LandingBits";
import OpenEnvActions from "./OpenEnvActions";
import {
  adoptBlockOf,
  catalogueById,
  lockedOf,
  subsetLineOf,
  supportTagOf,
} from "../_mock/catalogue";

/* Releases of a locked or open environment: pin, date, state, comparability. */
function VersionsBlock({ entry, onImport }) {
  const rel = entry?.release;
  if (!rel || !(entry.benchmark || entry.host)) return null;
  const b = entry.benchmark;
  const newer = b?.newer;
  const rows = [
    ...(newer
      ? [
          {
            v: newer.pin,
            date: "Upstream",
            state: "New · not comparable",
            why: newer.why,
            action: true,
          },
        ]
      : []),
    {
      v: b ? `${rel.version} · ${b.pin}` : rel.version,
      date: rel.updated || "2026-11",
      state: `${lockedOf(entry) ? "Locked" : "Unlocked"} · current`,
    },
  ];
  return (
    <Box
      sx={{
        px: 2.5,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Typography sx={{ typography: "s3", fontWeight: 600, mb: 0.25 }}>
        Versions
      </Typography>
      {rows.map((r) => (
        <Stack
          key={r.v}
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ typography: "s3", minHeight: 26 }}
        >
          <Box sx={{ width: 190, flexShrink: 0, color: "text.primary" }}>
            {r.v}
          </Box>
          <Box sx={{ width: 76, flexShrink: 0, color: "text.tertiary" }}>
            {r.date}
          </Box>
          <Tooltip arrow title={r.why || ""}>
            <Box
              sx={{
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {r.state}
            </Box>
          </Tooltip>
          {r.action && onImport && (
            <Button
              size="small"
              variant="outlined"
              onClick={onImport}
              sx={{
                flexShrink: 0,
                height: 22,
                color: "text.primary",
                borderColor: "divider",
                whiteSpace: "nowrap",
              }}
            >
              Import
            </Button>
          )}
        </Stack>
      ))}
    </Box>
  );
}
VersionsBlock.propTypes = {
  entry: PropTypes.object,
  onImport: PropTypes.func,
};

/*
  A prebuilt world, opened from its card (catalogue.md): what it is first —
  the task package — then Use it with your agent. A task that can't be adopted (Coming
  soon, Withdrawn) says why and can't be started; a retired release can
  still be used, with a notice.
*/
export default function WorldDrawer({
  world,
  onClose,
  onOpenWorld,
  /* Take a newer upstream version of a benchmark: opens the import. */
  onImportBenchmark,
  /* Opened from a card's action: "start" (Use with my agent) or "customize". */
  initialTab = "world",
}) {
  const [tab, setTab] = useState(initialTab);
  /* Access asked for, by world — the request goes to the owner named on it. */
  const [asked, setAsked] = useState({});
  useEffect(() => setTab(initialTab), [world?.id, initialTab]);
  const entry = world?.entry || null;
  const blocked = adoptBlockOf(entry);
  const replacement = entry?.release?.replacement
    ? catalogueById(entry.release.replacement)
    : null;
  return (
    <SideDrawer open={!!world} onClose={onClose} width={640}>
      {world && (
        <Box
          sx={{
            height: "100%",
            display: "flex",
            flexDirection: "column",
            minHeight: 0,
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2.5,
              py: 1.75,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box flex={1} minWidth={0}>
              <Stack direction="row" alignItems="center" spacing={1}>
                <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
                  {world.name}
                </Typography>
                <QuietTag>{world.typeLabel}</QuietTag>
                {supportTagOf(entry) && (
                  <QuietTag>{supportTagOf(entry)}</QuietTag>
                )}
                {lockedOf(entry) && (
                  <Tooltip
                    arrow
                    title="Tasks, splits and grader can't change · copy to edit"
                  >
                    <span>
                      <QuietTag>Locked</QuietTag>
                    </span>
                  </Tooltip>
                )}
                {subsetLineOf(entry) && <QuietTag>Subset</QuietTag>}
                {entry?.release?.testOnly && (
                  <QuietTag>Test only · no training</QuietTag>
                )}
              </Stack>
              <Typography
                noWrap
                sx={{ typography: "s2", color: "text.secondary" }}
              >
                {entry?.benchmark
                  ? [
                      `@ ${entry.benchmark.pin}`,
                      entry.benchmark.subset
                        ? `${entry.benchmark.subset.tasks} of ${entry.benchmark.subset.of} tasks`
                        : "All tasks",
                    ].join(" · ")
                  : entry?.host
                    ? `${entry.host.name} · ${entry.task}`
                    : entry
                      ? `${entry.task} · release ${entry.release.version}`
                      : "Use it with one of your agents."}
              </Typography>
            </Box>
            <IconButton
              size="small"
              onClick={onClose}
              aria-label="Close"
              sx={{ flexShrink: 0 }}
            >
              <Iconify icon="solar:close-linear" width={20} />
            </IconButton>
          </Stack>

          {/* Why it can't be started, or what a retired release means. */}
          {(blocked || entry?.release?.status === "retired") && (
            <Stack
              direction="row"
              spacing={1}
              alignItems="flex-start"
              sx={{
                px: 2.5,
                py: 1.25,
                borderBottom: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
                flexShrink: 0,
              }}
            >
              <Iconify
                icon="solar:info-circle-linear"
                width={16}
                sx={{ color: "text.secondary", flexShrink: 0, mt: "2px" }}
              />
              <Typography
                sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
              >
                {blocked || entry.release.note}
                {replacement && onOpenWorld && (
                  <>
                    {" "}
                    <Box
                      component="span"
                      role="button"
                      tabIndex={0}
                      onClick={() => onOpenWorld(replacement.id)}
                      onKeyDown={(e) =>
                        e.key === "Enter" && onOpenWorld(replacement.id)
                      }
                      sx={{
                        color: "text.primary",
                        textDecoration: "underline",
                        textUnderlineOffset: "3px",
                        cursor: "pointer",
                      }}
                    >
                      {`Use ${replacement.id} · ${replacement.task} instead`}
                    </Box>
                  </>
                )}
              </Typography>
              {entry?.release?.status === "access" && (
                <Button
                  size="small"
                  variant="outlined"
                  disabled={!!asked[entry.id]}
                  onClick={() => setAsked((a) => ({ ...a, [entry.id]: true }))}
                  sx={{
                    flexShrink: 0,
                    color: "text.primary",
                    borderColor: "divider",
                  }}
                >
                  {asked[entry.id] ? "Requested" : "Request access"}
                </Button>
              )}
            </Stack>
          )}

          <VersionsBlock
            entry={entry}
            onImport={
              onImportBenchmark ? () => onImportBenchmark(entry) : undefined
            }
          />

          <CustomTabs
            value={tab}
            onChange={(_, v) => setTab(v)}
            sx={{
              boxShadow: "none",
              px: 2.5,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Tab value="world" label="World" />
            <Tab value="start" label="Use with my agent" />
            {/* builder.md "Customize a ready environment": a private copy. */}
            <Tab value="customize" label="Customize" />
            {/* rl.md step 1: a trainer starts from the catalogue. */}
            {/* RL access is for chat and browser worlds (voice is refused by the endpoint). */}
            {entry && isRlEnv(world) && <Tab value="rl" label="RL training" />}
            {/* T26: a public benchmark proves its scores match its own grader. */}
            {entry?.benchmark && <Tab value="parity" label="Score parity" />}
          </CustomTabs>

          {/* Keyed by tab, so switching starts the new tab at its top. */}
          <Box key={tab} sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2 }}>
            {tab === "world" && <WorldPreview world={world} />}
            {tab === "rl" && <WorldRlAccess world={world} />}
            {tab === "parity" && <WorldParity entry={entry} />}
            {tab === "customize" && (
              <TemplateBuildPanel
                key={`${world.id}-customize`}
                mode="customize"
                template={world.template}
                entry={entry}
                blocked={blocked}
              />
            )}
            {tab === "start" && (
              <TemplateBuildPanel
                key={world.id}
                template={world.template}
                entry={entry}
                blocked={blocked}
              />
            )}
          </Box>
          {/* Read the world, then the next step is always in reach. */}
          {tab === "world" && (
            <Stack
              direction="row"
              justifyContent="flex-end"
              sx={{
                pl: 2.5,
                /* Clear of the floating help button in the corner. */
                pr: 9,
                py: 1.5,
                borderTop: "1px solid",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              {entry?.host && entry.release.status === "unsupported" ? (
                /* It runs where it lives, never here: the way in goes there. */
                <OpenEnvActions entry={entry} primary />
              ) : (
                (() => {
                  const why =
                    entry?.release?.status === "access"
                      ? "Request access first."
                      : "";
                  return (
                    <Tooltip arrow title={why}>
                      <span>
                        <Button
                          size="small"
                          variant="contained"
                          color="primary"
                          disabled={!!why}
                          onClick={() => setTab("start")}
                          endIcon={
                            <Iconify
                              icon="solar:arrow-right-linear"
                              width={16}
                            />
                          }
                        >
                          Use with my agent
                        </Button>
                      </span>
                    </Tooltip>
                  );
                })()
              )}
            </Stack>
          )}
        </Box>
      )}
    </SideDrawer>
  );
}
WorldDrawer.propTypes = {
  world: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  /* Open another catalogue task (a withdrawn task's replacement). */
  onOpenWorld: PropTypes.func,
  onImportBenchmark: PropTypes.func,
  initialTab: PropTypes.oneOf(["world", "start", "customize", "rl", "parity"]),
};
