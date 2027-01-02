import PropTypes from "prop-types";
import {
  forwardRef,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Skeleton,
  Slide,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import SideDrawer from "../components/SideDrawer";
import { UploadLockContext, useUploadLock } from "../components/uploadLock";
import DrawerCatalog from "./DrawerCatalog";
import {
  trackBuildDrawerOpened,
  trackBuildPathSelected,
} from "./buildTelemetry";
import ConnectSection from "./ConnectSection";
import DrawerUploadZone from "./forms/DrawerUploadZone";
import {
  CATALOG_ITEMS,
  connectItemsFor,
  connectNoteFor,
} from "./buildDrawerCatalog";
import useConnectWays, { requiresReading } from "./useConnectWays";
import {
  AGENT_WAY_PREFIX,
  buildDraftKey,
  clearBuildDrafts,
} from "./buildDraft";
import DiscardChangesDialog from "src/sections/agent-playground/connect/DiscardChangesDialog";
import {
  connectDraftRow,
  readConnectDraft,
  useDraftsVersion,
} from "src/sections/agent-playground/connect/connectDraft";
import {
  ConnectModeContext,
  ConnectNewAgentContext,
  connectSubtitleFor,
  connectTitleFor,
} from "./connectNewAgent";
import LogoTile from "./LogoTile";
import UiOnlyFlag from "../components/UiOnlyFlag";
import { uiOnlyText } from "../uiOnlyText";
import { useReadyEnvironments } from "./readyEnvironments";
import { BTN_SX, T12, T14 } from "./drawerStyles";
import { FORMS_BY_PANEL } from "./forms/formsByPanel";
import WorldsBrowser from "./starts/WorldsBrowser";
import { QuietTag } from "./starts/startBits";
import { resolveContainerImageWorldsEnabled } from "src/config-global";
import {
  CONTAINER_IMAGE_ITEM,
  FROM_CODE_ITEM,
  SCRATCH_ITEM,
  worldItem,
  worldWayOf,
} from "./starts/startItems";
import EnvironmentCatalogueView from "../catalogue/EnvironmentCatalogueView";
import { RL_ENVIRONMENT_COST_NOTE } from "./starts/fromCode";

const activeStartItems = () =>
  resolveContainerImageWorldsEnabled()
    ? [SCRATCH_ITEM, FROM_CODE_ITEM, CONTAINER_IMAGE_ITEM]
    : [SCRATCH_ITEM, FROM_CODE_ITEM];

const DRAWER_WIDTH = 960;
// Full width on a phone, the usual width and 96vw cap from sm up.
const DRAWER_PAPER_WIDTH = { xs: "100vw", sm: DRAWER_WIDTH };
const DRAWER_PAPER_MAX_WIDTH = { xs: "100vw", sm: "96vw" };

const CloseButton = forwardRef(function CloseButton(
  { label, onClick, disabled, icon = "solar:close-linear" },
  ref,
) {
  return (
    <IconButton
      ref={ref}
      aria-label={label}
      onClick={onClick}
      disabled={disabled}
      size="small"
      sx={{ color: "text.secondary", flexShrink: 0 }}
    >
      <Iconify icon={icon} width={16} />
    </IconButton>
  );
});
CloseButton.propTypes = {
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  icon: PropTypes.string,
};

const headerSx = {
  borderBottom: "1px solid",
  borderColor: "divider",
  flexShrink: 0,
};

// These setups keep a draft (no API keys in it), so closing them loses nothing.
const DRAFT_PANELS = new Set(["repo", "upload", "hosted", "livekit", "phone"]);

const titleOf = (layer, titles = {}) =>
  titles[layer.at] ||
  (layer.kind === "connect"
    ? connectTitleFor(layer.modality)
    : layer.item.setup.title || layer.item.name);

/**
 * the design's Build environment drawer: every way in, and the picked one's setup in
 * the same drawer, one drawer at a time. Every prebuilt world is a view of its
 * own. What opens over the list is a stack of layers: a setup, and from an
 * agent picker in it, the ways to connect a new agent and then that way's
 * form. Every layer stays mounted under the one above, so going back finds it
 * as it was. Each layer slides in over the one below, as the design's nested drawers
 * do. The back arrow (and Esc) slides it back out; the X closes the whole
 * drawer and keeps the drafts, which the page offers to continue. A click
 * outside never closes it. While a build is being created or a file is
 * uploading nothing closes, so the hand-off and the upload always finish.
 */
export default function BuildEnvironmentDrawer({
  open,
  onClose,
  way = null,
  catalogueOpen = false,
  onWayChange,
  onBrowseCatalogue,
  onBackFromCatalogue,
  initialContainerImage = null,
}) {
  // Keep the last open view while closing so the Build screen doesn't flash
  // during MUI Drawer's exit slide transition.
  const lastCatalogue = useRef(Boolean(catalogueOpen));
  if (open) lastCatalogue.current = Boolean(catalogueOpen);
  const showingCatalogue = lastCatalogue.current;
  // { kind: "setup", item, at, connect? } or { kind: "connect", modality,
  // onConnected, at }. `at` keys a layer, so opening a way again starts fresh,
  // keeping the agents it found.
  const [layers, setLayers] = useState([]);
  // "catalog", or "worlds" while browsing every prebuilt world (standalone fallback).
  const [view, setView] = useState("catalog");
  const [creating, setBusy] = useState(false);
  const [uploading, reportUpload] = useUploadLock();
  const busy = creating || uploading;
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  // An upload or repository the user is working on: kept on close, discarded only after asking.
  useDraftsVersion();
  const [discardWay, setDiscardWay] = useState(null);
  const clearOnExit = useRef(null);
  const hasChanges = (way) =>
    !!connectDraftRow(way, readConnectDraft(way, buildDraftKey(way, "flow")));
  // Setups typed into that keep no draft; × asks before losing them.
  const typedIn = useRef(new Set());
  const [agentWay, setAgentWay] = useState(null);
  const [resumeFrom, setResumeFrom] = useState(null);
  // Agents connected from here, which the agent pickers list first.
  const [samples, setSamples] = useState([]);
  const [backSteps, setBackSteps] = useState({});
  const [layerTitles, setLayerTitles] = useState({});
  const setLayerTitle = useCallback(
    (at, title) =>
      setLayerTitles((titles) => {
        if ((titles[at] || null) === (title || null)) return titles;
        const next = { ...titles };
        if (title) next[at] = title;
        else delete next[at];
        return next;
      }),
    [],
  );
  const setBackStep = useCallback(
    (at, step) =>
      setBackSteps((steps) => {
        if (steps[at] === step) return steps;
        const next = { ...steps };
        if (step) next[at] = step;
        else delete next[at];
        return next;
      }),
    [],
  );
  const {
    items: availableItems,
    note: availabilityNote,
    operatorHint: availabilityHint,
    pending: availabilityPending,
  } = useConnectWays({ enabled: Boolean(open) });
  const {
    worlds,
    isLoading: worldsLoading,
    isLoaded: worldsLoaded,
    error: worldsError,
    refetch: refetchWorlds,
  } = useReadyEnvironments({ enabled: open && !showingCatalogue });
  const nextAt = useRef(0);
  const backRef = useRef(null);
  const scrollBoxes = useRef(new Map());
  const depth = useRef(0);
  const stageRef = useRef(null);
  const theme = useTheme();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");

  const push = useCallback((layer) => {
    nextAt.current += 1;
    const at = nextAt.current;
    setLayers((ls) => [...ls, { ...layer, at }]);
  }, []);
  const wasDrawerOpen = useRef(false);
  useEffect(() => {
    const isOpen = Boolean(open && !showingCatalogue);
    if (isOpen && !wasDrawerOpen.current) {
      trackBuildDrawerOpened({ way, resumed: Boolean(way) });
    }
    wasDrawerOpen.current = isOpen;
  }, [open, showingCatalogue, way]);

  const pick = (it) => {
    clearBuildDrafts(it.id, ["flow"]);
    trackBuildPathSelected({
      way: it.id,
      panel: it.setup?.panel,
      resumed: false,
    });
    push({ kind: "setup", item: it });
  };
  const requestConnect = useCallback(
    ({ modality = null, onConnected }) =>
      push({ kind: "connect", modality, onConnected }),
    [push],
  );
  const connectApi = useMemo(
    () => ({ requestConnect, samples }),
    [requestConnect, samples],
  );

  // The connect layer and the form over it give way to the setup that asked.
  const finishConnect = (connectLayer, agent) => {
    setLayers((ls) =>
      ls.map((l) => (l.at >= connectLayer.at ? { ...l, leaving: true } : l)),
    );
    setSamples((s) => [agent, ...s]);
    enqueueSnackbar(
      uiOnlyText(
        `UI only: ${agent.name} was added as a sample agent for this setup.`,
        `${agent.name} was added for this setup.`,
      ),
      { variant: "info" },
    );
    connectLayer.onConnected?.(agent);
  };
  const pickToConnect = (connectLayer) => (it) =>
    push({
      kind: "setup",
      item: it,
      connect: {
        item: it,
        modality: connectLayer.modality,
        onConnected: (agent) => finishConnect(connectLayer, agent),
      },
    });

  // A layer going back stays until it has slid out.
  const live = layers.filter((l) => !l.leaving);
  const top = live[live.length - 1] || null;

  // A layer opens at its top, with focus on its way back.
  const topAt = top?.at;
  const count = live.length;
  useEffect(() => {
    const opened = count > depth.current;
    depth.current = count;
    if (topAt == null) return;
    const box = scrollBoxes.current.get(topAt);
    if (opened && box) box.scrollTop = 0;
    backRef.current?.focus({ preventScroll: true });
  }, [topAt, count]);

  // Reset once the drawer has slid shut, so it doesn't flip to the catalog on the way out.
  const resetPending = useRef(false);
  const reset = () => {
    resetPending.current = false;
    setLayers([]);
    setView("catalog");
    setSamples([]);
    setAgentWay(null);
    setResumeFrom(null);
    typedIn.current.clear();
  };
  const finish = () => {
    resetPending.current = true;
    setConfirmDiscard(false);
    onClose();
  };
  // Reopened mid-slide, the slide never finishes: reset before the new open paints.
  useLayoutEffect(() => {
    if (open && resetPending.current) reset();
  }, [open]);
  const requestClose = () => {
    if (busy) return;
    if (live.some((l) => typedIn.current.has(l.at))) setConfirmDiscard(true);
    else finish();
  };
  const back = () => {
    if (busy || !top) return;
    const step = backSteps[top.at];
    if (step) {
      step();
      return;
    }
    setLayers((ls) =>
      ls.map((l) => (l.at === top.at ? { ...l, leaving: true } : l)),
    );
  };
  const removeLayer = (at) =>
    setLayers((ls) => ls.filter((l) => !(l.leaving && l.at === at)));
  const close = () => {
    if (busy) return;
    if (top) {
      back();
      return;
    }
    if (showingCatalogue) {
      if (onBackFromCatalogue) onBackFromCatalogue();
      else finish();
      return;
    }
    if (view === "worlds") {
      setView("catalog");
      return;
    }
    finish();
  };
  const closeAll = requestClose;

  // Transitioning into the Catalogue view clears any open build layers so no
  // stale setup layer lingers or writes `build=` back into the URL.
  useEffect(() => {
    if (!showingCatalogue) return;
    setLayers([]);
    setAgentWay(null);
    setResumeFrom(null);
    setView("catalog");
  }, [showingCatalogue]);

  // Keep keyboard focus anchored when switching between Build and Catalogue
  // inside the drawer so unmounting the trigger doesn't drop focus to the paper.
  const prevCatalogueOpen = useRef(Boolean(open && catalogueOpen));
  useEffect(() => {
    const activeCatalogue = Boolean(open && catalogueOpen);
    const prev = prevCatalogueOpen.current;
    prevCatalogueOpen.current = activeCatalogue;
    if (!open || prev === activeCatalogue) return;
    const root = stageRef.current;
    if (!root) return;
    if (activeCatalogue) {
      root
        .querySelector('button[aria-label="Back to build environment"]')
        ?.focus({ preventScroll: true });
      return;
    }
    const browseBtn = Array.from(root.querySelectorAll("button")).find((btn) =>
      /^Browse all(?:\s+\d+)?$/.test((btn.textContent || "").trim()),
    );
    (browseBtn || root.querySelector('button[aria-label="Close"]'))?.focus({
      preventScroll: true,
    });
  }, [open, catalogueOpen]);

  const startItemsForResume = activeStartItems();
  const resumeWorld = open && !showingCatalogue && way ? worldWayOf(way) : null;
  const resumeItem =
    open && !showingCatalogue && way
      ? [...startItemsForResume, ...CATALOG_ITEMS].find((it) => it.id === way)
      : null;
  // While resuming a deep link into a setup layer, keep the catalog drop zone
  // disabled so it never briefly mounts a folder input that unmounts when the
  // layer pushes.
  const resumingSetup = Boolean(
    open &&
      !showingCatalogue &&
      resumeFrom === null &&
      count === 0 &&
      !agentWay &&
      ((resumeWorld &&
        worldsLoaded &&
        worlds.some((w) => w.id === resumeWorld.worldId)) ||
        (resumeItem &&
          (startItemsForResume.includes(resumeItem) ||
            availableItems.includes(resumeItem) ||
            (requiresReading(resumeItem) && availabilityPending)))),
  );

  const resumed = useRef(false);
  useEffect(() => {
    if (!open || showingCatalogue) {
      resumed.current = false;
      setResumeFrom(null);
      return;
    }
    if (resumed.current) return;
    const worldWay = worldWayOf(way);
    // A ready environment's way waits for its list, unless another is picked meanwhile.
    const picked = count > 0 || Boolean(agentWay);
    if (worldWay && !worldsLoaded && !picked) return;
    const startItems = activeStartItems();
    const item =
      way && [...startItems, ...CATALOG_ITEMS].find((it) => it.id === way);
    if (requiresReading(item) && availabilityPending && !picked) return;
    resumed.current = true;
    setResumeFrom(way ?? "");
    if (worldWay) {
      const world = worlds.find((w) => w.id === worldWay.worldId);
      if (world && !picked) {
        const resumedWorldItem = worldItem(world, worldWay.tab);
        trackBuildPathSelected({
          way: resumedWorldItem.id,
          panel: resumedWorldItem.setup?.panel,
          resumed: true,
        });
        push({
          kind: "setup",
          item: resumedWorldItem,
          resumed: true,
        });
      }
      return;
    }
    if (!picked && (startItems.includes(item) || availableItems.includes(item))) {
      trackBuildPathSelected({
        way: item.id,
        panel: item.setup?.panel,
        resumed: true,
      });
      push({ kind: "setup", item, resumed: true });
    }
  }, [
    open,
    showingCatalogue,
    way,
    push,
    worlds,
    worldsLoaded,
    count,
    agentWay,
    availableItems,
    availabilityPending,
  ]);

  const setupWay = live.find((l) => l.kind === "setup")?.item?.id || "";
  const currentWay = setupWay || agentWay || "";
  useEffect(() => {
    if (
      open &&
      !showingCatalogue &&
      resumed.current &&
      currentWay !== (way ?? "")
    ) {
      onWayChange?.(currentWay);
    }
  }, [open, showingCatalogue, way, currentWay, onWayChange]);

  const layerHeader = (layer) => {
    const index = live.indexOf(layer);
    const under = index > 0 ? live[index - 1] : null;
    const isTop = layer === top;
    const backLabel = backSteps[layer.at]
      ? "Back to the agents we found"
      : under
        ? `Back to ${titleOf(under, layerTitles)}`
        : view === "worlds"
          ? "Back to ready environments"
          : "Back to build environment";
    const item = layer.kind === "setup" ? layer.item : null;
    const setup = item?.setup;
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ ...headerSx, px: 2.5, py: 1.75 }}
      >
        <CloseButton
          ref={isTop ? backRef : undefined}
          label={backLabel}
          icon="solar:alt-arrow-left-linear"
          onClick={back}
          disabled={busy}
        />
        {item && (item.logo || item.icon) && (
          <LogoTile logo={item.logo} icon={item.icon} size={36} />
        )}
        <Box flex={1} minWidth={0}>
          <Stack
            data-testid="layer-header-title-row"
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            spacing={0}
            columnGap={1}
            rowGap={0.5}
            minWidth={0}
          >
            <Typography
              noWrap
              sx={{ ...T14, fontWeight: 600, minWidth: 0, maxWidth: "100%" }}
            >
              {titleOf(layer, layerTitles)}
            </Typography>
            {item?.tag && <QuietTag>{item.tag}</QuietTag>}
            {(setup?.uiOnly || layer.connect) && <UiOnlyFlag />}
          </Stack>
          {item ? (
            setup.subtitle && (
              <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
                {setup.subtitle}
              </Typography>
            )
          ) : (
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {connectSubtitleFor(layer.modality)}
            </Typography>
          )}
        </Box>
        {isTop && item && hasChanges(item.id) && (
          <Button variant="outlined"
            size="small"
            color="inherit"
            disabled={busy}
            onClick={() => setDiscardWay(item.id)}
            sx={{ flexShrink: 0, color: "text.secondary" }}
          >
            Discard changes
          </Button>
        )}
        <CloseButton label="Close" onClick={closeAll} disabled={busy} />
      </Stack>
    );
  };

  let header;
  if (view === "worlds") {
    header = (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ ...headerSx, px: 3, py: 2 }}
      >
        <CloseButton
          label="Back to build environment"
          icon="solar:alt-arrow-left-linear"
          onClick={() => setView("catalog")}
        />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ ...T14, fontWeight: 600 }}>
            Ready environments
            {!worldsLoading && !worldsError && (
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500, ml: 0.75 }}
              >
                {worlds.length}
              </Box>
            )}
          </Typography>
          <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
            Tables, tools, rules and scenarios, ready made. Use one with your
            agent, or customize a copy.
          </Typography>
        </Box>
        <CloseButton label="Close" onClick={closeAll} disabled={busy} />
      </Stack>
    );
  } else {
    header = (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ ...headerSx, px: 3, py: 2 }}
      >
        <Box flex={1} minWidth={0}>
          <Typography sx={{ ...T14, fontWeight: 600 }}>
            Build environment
          </Typography>
          <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
            Connect an agent or design an environment from scratch.
          </Typography>
          <Typography
            data-testid="rl-drawer-cost-note"
            sx={{ ...T12, color: "text.secondary", mt: 0.25 }}
          >
            {RL_ENVIRONMENT_COST_NOTE}
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => pick(SCRATCH_ITEM)}
          startIcon={<Iconify icon="solar:document-add-linear" width={13} />}
          sx={{ ...BTN_SX, flexShrink: 0 }}
        >
          Build from scratch
        </Button>
        <CloseButton label="Close" onClick={closeAll} disabled={busy} />
      </Stack>
    );
  }

  // The list stays mounted under the layers, so back returns to the same tab,
  // search and scroll position.
  const list =
    view === "worlds" ? (
      <WorldsBrowser
        worlds={worlds}
        isLoading={worldsLoading}
        error={worldsError}
        onRetry={() => refetchWorlds()}
        onOpenWorld={(w, tab) => pick(worldItem(w, tab))}
      />
    ) : (
      <DrawerCatalog
        items={availableItems}
        availabilityNote={availabilityNote}
        availabilityHint={availabilityHint}
        covered={!!top || resumingSetup}
        onPick={pick}
        onBrowseWorlds={onBrowseCatalogue || (() => setView("worlds"))}
        resumeAgentId={
          resumeFrom?.startsWith(AGENT_WAY_PREFIX)
            ? resumeFrom.slice(AGENT_WAY_PREFIX.length)
            : null
        }
        onAgentDialog={(id) =>
          setAgentWay(id ? `${AGENT_WAY_PREFIX}${id}` : null)
        }
      />
    );
  const scrollSx = { flex: 1, minHeight: 0, overflow: "auto" };

  const layerBody = (layer) => {
    if (layer.kind === "connect") {
      return (
        <Box sx={{ pb: 4 }}>
          <ConnectSection
            items={connectItemsFor(layer.modality, availableItems)}
            availabilityNote={availabilityNote}
            availabilityHint={availabilityHint}
            channelNote={connectNoteFor(layer.modality, availableItems)}
            head={false}
            onPick={pickToConnect(layer)}
            uploadSlot={(slot) => (
              <DrawerUploadZone {...slot} disabled={layer !== top} />
            )}
          />
        </Box>
      );
    }
    if (layer.item.setup.uiOnly || layer.connect) {
      return <Alert severity="info">This setup is unavailable.</Alert>;
    }
    const Form = FORMS_BY_PANEL[layer.item.setup.panel];
    const containerImageProps =
      layer.item.setup.panel === "containerImage" && initialContainerImage
        ? {
            initialWorldName: initialContainerImage.worldName,
            initialRuntime: initialContainerImage.runtime,
          }
        : {};
    const form = (
      <Form
        item={layer.item}
        onBusyChange={setBusy}
        layerAt={layer.at}
        onBackStep={setBackStep}
        onTitle={setLayerTitle}
        onOtherWorld={() => {
          if (busy) return;
          back();
          if (onBrowseCatalogue) onBrowseCatalogue();
          else setView("worlds");
        }}
        {...containerImageProps}
      />
    );
    return layer.connect ? (
      <ConnectModeContext.Provider value={layer.connect}>
        {form}
      </ConnectModeContext.Provider>
    ) : (
      form
    );
  };
  const layerPad = (layer) =>
    layer.kind === "connect"
      ? { px: 3, pt: 2.5 }
      : // No bottom padding: the form's sticky footer has to meet the
        // drawer's edge, or the fields scroll into view under it.
        layer.item.setup.flush
        ? { p: 0 }
        : { px: 2, pt: 2 };

  const slideMs = reduceMotion
    ? 0
    : {
        enter: theme.transitions.duration.enteringScreen,
        exit: theme.transitions.duration.leavingScreen,
      };

  return (
    <SideDrawer
      open={open}
      onClose={(_event, reason) => {
        if (reason !== "backdropClick") close();
      }}
      onExited={() => {
        if (resetPending.current) reset();
        // The flow can still save while it slides out; clear again once it's gone.
        if (clearOnExit.current) clearBuildDrafts(clearOnExit.current);
        clearOnExit.current = null;
      }}
      width={DRAWER_PAPER_WIDTH}
      maxWidth={DRAWER_PAPER_MAX_WIDTH}
      label="Build environment"
      hideClose
    >
      <UploadLockContext.Provider value={reportUpload}>
        <ConnectNewAgentContext.Provider value={connectApi}>
          <Box
            ref={stageRef}
            sx={{
              position: "relative",
              height: "100%",
              overflow: "hidden",
            }}
          >
            <Box
              aria-hidden={!!top || undefined}
              inert={top ? "" : undefined}
              sx={{
                height: "100%",
                display: "flex",
                flexDirection: "column",
                minHeight: 0,
              }}
            >
              {/* A resumed setup opens in place; until it does, its shape instead of the start screen. */}
              {resumingSetup ? (
                <Box data-testid="build-resume-skeleton">
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1.5}
                    sx={{ ...headerSx, px: 2.5, py: 1.75 }}
                  >
                    <Skeleton
                      variant="rounded"
                      width={36}
                      height={36}
                      sx={{ bgcolor: "divider" }}
                    />
                    <Skeleton width={160} sx={{ bgcolor: "divider" }} />
                  </Stack>
                  <Stack spacing={1.5} sx={{ px: 2, pt: 2 }}>
                    <Skeleton
                      variant="rounded"
                      height={120}
                      sx={{ bgcolor: "divider" }}
                    />
                    <Skeleton width="60%" sx={{ bgcolor: "divider" }} />
                    <Skeleton width="40%" sx={{ bgcolor: "divider" }} />
                  </Stack>
                </Box>
              ) : showingCatalogue ? (
                <EnvironmentCatalogueView
                  inDrawer
                  onBack={onBackFromCatalogue || finish}
                  backLabel="Back to build environment"
                  onClose={closeAll}
                />
              ) : (
                <>
                  {header}
                  <Box sx={{ ...scrollSx, px: 3, pt: 2.5 }}>{list}</Box>
                </>
              )}
            </Box>
            {layers.map((layer) => (
              <Slide
                key={layer.at}
                direction="left"
                in={!layer.leaving}
                appear={!layer.resumed}
                container={stageRef.current}
                timeout={slideMs}
                onExited={() => removeLayer(layer.at)}
              >
                <Box
                  aria-hidden={layer !== top || undefined}
                  inert={layer !== top ? "" : undefined}
                  sx={{
                    position: "absolute",
                    inset: 0,
                    display: "flex",
                    flexDirection: "column",
                    minHeight: 0,
                    bgcolor: "background.paper",
                    boxShadow: (t) =>
                      `-10px 0 40px ${alpha(t.palette.common.black, 0.18)}`,
                  }}
                >
                  {layerHeader(layer)}
                  <Box
                    ref={(el) => {
                      if (el) scrollBoxes.current.set(layer.at, el);
                      else scrollBoxes.current.delete(layer.at);
                    }}
                    sx={{ ...scrollSx, ...layerPad(layer) }}
                    onChange={
                      layer.kind === "setup" &&
                      !DRAFT_PANELS.has(layer.item.setup.panel)
                        ? () => typedIn.current.add(layer.at)
                        : undefined
                    }
                  >
                    {layerBody(layer)}
                  </Box>
                </Box>
              </Slide>
            ))}
          </Box>
        </ConnectNewAgentContext.Provider>
      </UploadLockContext.Provider>
      <ConfirmDialog
        open={confirmDiscard}
        onClose={() => setConfirmDiscard(false)}
        focusCancel
        title="Discard this environment?"
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            Changes will be discarded. What you entered for this environment
            won&apos;t be kept.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={finish}
          >
            Discard
          </Button>
        }
      />
      <DiscardChangesDialog
        open={!!discardWay}
        onCancel={() => setDiscardWay(null)}
        onDiscard={() => {
          clearBuildDrafts(discardWay);
          clearOnExit.current = discardWay;
          setDiscardWay(null);
          finish();
        }}
      />
    </SideDrawer>
  );
}
BuildEnvironmentDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  way: PropTypes.string,
  catalogueOpen: PropTypes.bool,
  onWayChange: PropTypes.func,
  onBrowseCatalogue: PropTypes.func,
  onBackFromCatalogue: PropTypes.func,
  initialContainerImage: PropTypes.shape({
    worldName: PropTypes.string,
    runtime: PropTypes.string,
  }),
};
