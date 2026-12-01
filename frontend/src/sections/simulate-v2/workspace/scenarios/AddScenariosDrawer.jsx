import PropTypes from "prop-types";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import DatasetPanel from "./DatasetPanel";
import UploadTranscriptPanel from "./UploadTranscriptPanel";
import { enqueueSnackbar } from "notistack";
import { useEnvState } from "../../store";
import { useRoleGates } from "../../_mock/previewRole";
import { currentEnvVersion } from "../../_mock/versions";
import { sourceOf } from "../../_mock/scenarioProvenance";
import { validateRows, validatePatch } from "../../_mock/scenarioOrg";
import ErrorFeedImport from "./ErrorFeedImport";
import FailingCasesImport from "./FailingCasesImport";
import ProductionReplayImport from "./ProductionReplayImport";
import { injectComposerScaffold } from "../../_mock/composerScaffoldBus";
import {
  productionScenariosOn,
  PRODUCTION_OFF_REASON,
} from "../../_mock/rsiModel";
import { useWorkspaceSettings } from "../../store";
import { focusRing } from "../../components/clickable";
import {
  PRODUCTION_ROUTES,
  addSourceOf,
  datasetImportOf,
  routeOfLink,
} from "./addScenarioRoutes";

/* The builder chat is the other way to add scenarios — say what's missing and
   it writes them. This is the skill chip that hands the job over. */
const ADD_IN_CHAT = {
  label: "Add scenarios",
  prompt: "Add scenarios",
  icon: "solar:layers-minimalistic-linear",
  placeholder:
    "Describe what's missing — e.g. callers disputing a double charge…",
};

/**
 * Add scenarios — the one way in on the Scenarios tab.
 *
 * Scenarios already exist by the time anyone reaches this screen — they are
 * derived from the agent when the environment is built. So these routes are
 * not how you get scenarios, they are how you add ones the derivation could
 * not know to write.
 *
 * Every source is shown the same way, in two rows — Write new and Import
 * evidence (the plan's names) — and ends one of two ways, with the same
 * last button, "Create N drafts": evidence (Observe, an Error Feed issue, a
 * dataset, a transcript) opens the review of imported evidence; written
 * scenarios (failing-case variations, and the builder chat — one line above
 * the tiles, since it hands off to the chat rather than opening a panel; it
 * also takes a script, SOP or runbook attached there)
 * wait in the table as a proposed batch with "Add N to scenarios".
 */
const GROUPS = [
  {
    /* The real build's names (feat/TH-10711-imports-in-drawer) — each ends
       in the review of imported evidence (failing cases end as proposals). */
    label: "From what already happened",
    routes: [
      /* The exact traces or sessions picked become reviewed drafts. */
      {
        id: "observe",
        label: "From production",
        icon: "solar:server-linear",
        blurb: "Traces or sessions from Observe",
      },
      {
        id: "error-feed",
        label: "From an Error Feed issue",
        icon: "solar:bug-linear",
        blurb: "An issue's failing conversations",
      },
      {
        id: "failing",
        label: "From failing cases",
        icon: "solar:restart-linear",
        blurb: "Failed or flaky in this environment's runs",
      },
      {
        id: "dataset",
        label: "From a dataset",
        icon: "solar:database-linear",
        blurb: "Each row becomes a draft",
      },
      {
        id: "files",
        label: "Upload transcript or file",
        icon: "solar:upload-minimalistic-linear",
        blurb: "Transcripts, CSV or JSON",
      },
    ],
  },
];
/* Both rows share one column count, so tiles line up across them. */
const COLS = Math.max(...GROUPS.map((g) => g.routes.length));

export default function AddScenariosDrawer({
  open,
  onClose,
  env,
  envState,
  selected,
  onAdd,
  initialRoute,
}) {
  const [searchParams] = useSearchParams();
  const [route, setRoute] = useState(() =>
    routeOfLink(initialRoute, searchParams),
  );
  /* Production-derived sources follow the workspace-admin switch in Settings. */
  const { settings: workspaceSettings } = useWorkspaceSettings();
  const productionOff = !productionScenariosOn(envState, workspaceSettings);
  const offRoute = productionOff && PRODUCTION_ROUTES.has(route);

  const close = () => {
    setRoute(null);
    onClose();
  };

  /* Close first, then let the parent show the confirmation toast. */
  const add = (rows) => {
    onAdd(rows, addSourceOf(route, rows));
    close();
  };
  /* Re-check only what's still blocked, under the same import. */
  const { patch } = useEnvState(env?.id);
  const gates = useRoleGates();
  const blocked = (envState?.scenarios || []).filter((r) => r.blocked);
  const retryBlocked =
    blocked.length && gates.canEdit
      ? () => {
          const res = validateRows(
            blocked,
            env,
            currentEnvVersion(env, envState).label,
            envState,
          );
          patch(validatePatch(envState, res));
          const ok = res.filter((x) => x.result.pass).length;
          enqueueSnackbar(
            `${ok} of ${res.length} now pass and are ready to add; ${res.length - ok} still blocked.`,
            { variant: ok ? "success" : "info" },
          );
        }
      : null;

  const toggle = (id) => {
    setDatasetOpen(null);
    setRoute((r) => (r === id ? null : id));
  };
  /* A CSV/JSON just uploaded opens From a dataset on it, every row ticked. */
  const [datasetOpen, setDatasetOpen] = useState(null);
  /* The pinned footer's slot, where the open panel puts its primary action. */
  const [footer, setFooter] = useState(null);

  /* Close, then hand over once the drawer is gone — a closing drawer hands
     focus back to the button that opened it, which would pull the cursor
     straight out of the chat. */
  const openChat = () => {
    close();
    setTimeout(() => injectComposerScaffold(ADD_IN_CHAT), 260);
  };

  return (
    <SideDrawer open={open} onClose={close} width={960}>
      <Stack sx={{ height: "100%" }}>
        {/*
          Header stays constant — no title-swap when a route is picked.
          The card grid is always visible below it, so the reader always
          knows which route they're on (the highlighted card) and can
          switch routes without a back button.
        */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={2}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m2", fontWeight: 600 }}>
              Add scenarios
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              Add the cases your scenarios don&apos;t cover yet.
            </Typography>
          </Box>
          <IconButton size="small" onClick={close}>
            <Iconify
              icon="solar:close-circle-linear"
              width={20}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Stack>

        {/*
          Body is a vertical flex column now. The card grid stays at its
          natural height at the top; the picker below it takes flex: 1 so
          its section-card frame extends all the way to the bottom of the
          drawer instead of stopping after the last table row.
        */}
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            overflow: "auto",
            p: 2.5,
            display: "flex",
            flexDirection: "column",
          }}
        >
          {/*
            Cards always render; the active one shows the same border
            and tint as the coverage-depth picks below. When one is picked, the picker renders directly
            below the grid rather than replacing it, so switching to a
            different route is one click, not click-back-click.
          */}
          <Stack spacing={1.5} sx={{ flexShrink: 0, mb: route ? 2.5 : 0 }}>
            {/* The builder chat isn't an import — it hands off to the chat,
                so it's one line, not a tile on a row of its own. */}
            <ChatLine onOpen={openChat} />
            {GROUPS.map((g) => (
              <Box key={g.label}>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontWeight: 500,
                    mb: 0.75,
                  }}
                >
                  {g.label}
                </Typography>
                <Box
                  sx={{
                    display: "grid",
                    gap: 1,
                    gridTemplateColumns: {
                      xs: "repeat(2, minmax(0, 1fr))",
                      md: `repeat(${COLS}, minmax(0, 1fr))`,
                    },
                  }}
                >
                  {g.routes.map((r) => {
                    const off = productionOff && PRODUCTION_ROUTES.has(r.id);
                    return (
                      <SourceTile
                        key={r.id}
                        route={r}
                        active={route === r.id}
                        off={off}
                        onClick={() => toggle(r.id)}
                      />
                    );
                  })}
                </Box>
              </Box>
            ))}
          </Stack>

          {/* picker fills the remaining vertical space so the section-card
              frame reaches the bottom of the drawer instead of clipping
              right after the last row */}
          <Box
            sx={{
              flex: 1,
              minHeight: 0,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {offRoute && (
              <Stack
                alignItems="center"
                spacing={1}
                sx={{
                  py: 6,
                  px: 3,
                  textAlign: "center",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                }}
              >
                <Iconify
                  icon="solar:server-linear"
                  width={26}
                  sx={{ color: "text.disabled" }}
                />
                <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                  Scenarios from production are off
                </Typography>
                <Typography
                  sx={{
                    typography: "s2",
                    color: "text.tertiary",
                    maxWidth: 520,
                  }}
                >
                  {PRODUCTION_OFF_REASON}
                </Typography>
              </Stack>
            )}
            {route === "error-feed" && !offRoute && (
              <ErrorFeedImport
                env={env}
                envState={envState}
                onAdd={add}
                selected={selected}
                onClose={close}
                onSwitch={(id) => {
                  setDatasetOpen(null);
                  setRoute(id);
                }}
              />
            )}
            {route === "files" && (
              <PanelFrame>
                <UploadTranscriptPanel
                  key={datasetOpen?.uploadMode || "transcript"}
                  env={env}
                  envState={envState}
                  onAdd={add}
                  footer={footer}
                  initialMode={datasetOpen?.uploadMode || "transcript"}
                  onDataset={(ds) => {
                    setDatasetOpen({ id: ds.id, pickAll: true });
                    setRoute("dataset");
                  }}
                />
              </PanelFrame>
            )}
            {route === "observe" && !offRoute && (
              <ProductionReplayImport
                key={route}
                mode={route}
                env={env}
                envState={envState}
                onAdd={add}
                selected={selected}
                footer={footer}
              />
            )}
            {route === "failing" && (
              <FailingCasesImport
                env={env}
                envState={envState}
                onAdd={add}
                selected={selected}
              />
            )}
            {route === "dataset" && (
              <PanelFrame>
                <DatasetPanel
                  key={datasetOpen?.id || "datasets"}
                  env={env}
                  envState={envState}
                  preselected={
                    datasetOpen?.id
                      ? {
                          datasetId: datasetOpen.id,
                          selectedAllRows: !!datasetOpen.pickAll,
                        }
                      : null
                  }
                  onAdd={(rows, dataset) => add(datasetImportOf(rows, dataset))}
                  onUpload={() => {
                    setDatasetOpen({ uploadMode: "file" });
                    setRoute("files");
                  }}
                  footer={footer}
                />
              </PanelFrame>
            )}
          </Box>
          {/* Every import's counts stay — created, blocked, duplicate — and
              Retry re-checks only the blocked ones. */}
          {!route && (envState?.importHistory || []).length > 0 && (
            <Box sx={{ mt: 2 }}>
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.tertiary",
                  mb: 0.5,
                }}
              >
                Recent imports
              </Typography>
              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                }}
              >
                {[...envState.importHistory]
                  .reverse()
                  .slice(0, 5)
                  .map((h) => (
                    <Stack
                      key={h.at}
                      direction="row"
                      spacing={1.5}
                      alignItems="center"
                      sx={{
                        px: 1.25,
                        py: 0.75,
                        "& + &": {
                          borderTop: "1px solid",
                          borderColor: "divider",
                        },
                      }}
                    >
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.tertiary",
                          width: 92,
                          flexShrink: 0,
                        }}
                      >
                        {new Date(h.at).toLocaleString("en-GB", {
                          day: "numeric",
                          month: "short",
                          hour: "2-digit",
                          minute: "2-digit",
                        })}
                      </Typography>
                      <Typography sx={{ typography: "s3", flex: 1 }}>
                        {[
                          sourceOf(h.source).label,
                          `${h.created} created`,
                          /* Imported evidence never reads "blocked": a case
                             waits for the environment instead. */
                          h.needsEnvironment == null
                            ? `${h.blocked} blocked`
                            : h.needsEnvironment
                              ? `${h.needsEnvironment} need the environment`
                              : null,
                          `${h.duplicate} duplicate`,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </Typography>
                      {h.blocked > 0 && retryBlocked && (
                        <Button
                          variant="outlined"
                          size="small"
                          onClick={retryBlocked}
                          sx={{ minWidth: 0 }}
                        >
                          Retry blocked
                        </Button>
                      )}
                    </Stack>
                  ))}
              </Box>
            </Box>
          )}
        </Box>

        {/* Pinned footer (the real build): Cancel, and beside it the open
            panel's one primary action. */}
        {
          <Stack
            direction="row"
            justifyContent="flex-end"
            gap={1}
            sx={{
              px: 2.5,
              py: 1.75,
              borderTop: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Button
              size="small"
              onClick={close}
              sx={{ color: "text.secondary" }}
            >
              Cancel
            </Button>
            <Box ref={setFooter} sx={{ display: "contents" }} />
          </Stack>
        }
      </Stack>
    </SideDrawer>
  );
}

AddScenariosDrawer.propTypes = {
  initialRoute: PropTypes.string,
  open: PropTypes.bool,
  onClose: PropTypes.func,
  env: PropTypes.object,
  envState: PropTypes.object,
  selected: PropTypes.array,
  onAdd: PropTypes.func,
};

/* From chat, as one line: describe it (or attach a script or SOP) and the
   builder writes them, as a proposed batch. */
function ChatLine({ onOpen }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{
        px: 1.5,
        py: 1.25,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <Iconify
        icon="solar:chat-round-line-linear"
        width={16}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          Rather describe it, or attach a script or SOP?
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          The builder writes them in chat, as a batch you add when they look
          right.
        </Typography>
      </Box>
      <Button
        size="small"
        variant="outlined"
        onClick={onOpen}
        startIcon={<Iconify icon="solar:chat-round-line-linear" width={14} />}
        sx={{ flexShrink: 0 }}
      >
        Open chat
      </Button>
    </Stack>
  );
}
ChatLine.propTypes = { onOpen: PropTypes.func.isRequired };

/* The bordered frame an imported source's panel sits in (the real build). */
function PanelFrame({ children }) {
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      {children}
    </Box>
  );
}
PanelFrame.propTypes = { children: PropTypes.node };

/* One source: icon, name and one line — every source the same shape. */
function SourceTile({ route, active, off = false, onClick }) {
  return (
    <ButtonBase
      type="button"
      title={off ? PRODUCTION_OFF_REASON : undefined}
      onClick={onClick}
      aria-pressed={active}
      sx={{
        ...focusRing,
        ...(off && { opacity: 0.6 }),
        display: "flex",
        width: 1,
        minWidth: 0,
        alignItems: "flex-start",
        justifyContent: "flex-start",
        gap: 1,
        px: 1.25,
        py: 1,
        textAlign: "left",
        font: "inherit",
        borderRadius: "8px",
        border: "1px solid",
        borderColor: active ? "text.primary" : "divider",
        /* The real build's tile (PR #5137): the open one is outlined and
           filled grey. */
        bgcolor: active ? "action.selected" : "background.paper",
        transition: "border-color .16s ease",
        "&:hover": { borderColor: active ? "text.primary" : "text.tertiary" },
      }}
    >
      <Iconify
        icon={route.icon}
        width={16}
        sx={{ color: "text.secondary", mt: "2px", flexShrink: 0 }}
      />
      <Box minWidth={0}>
        <Typography
          sx={{ typography: "s2", fontWeight: 600, color: "text.primary" }}
        >
          {route.label}
        </Typography>
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            display: "-webkit-box",
            WebkitLineClamp: 2,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }}
        >
          {off ? "Off in Settings" : route.blurb}
        </Typography>
      </Box>
    </ButtonBase>
  );
}
SourceTile.propTypes = {
  route: PropTypes.object,
  active: PropTypes.bool,
  off: PropTypes.bool,
  onClick: PropTypes.func,
};
