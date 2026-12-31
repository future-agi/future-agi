import { useCallback, useEffect, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useSearchParams } from "react-router-dom";
import { Box, Button, Stack, Tab, Tabs } from "@mui/material";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import useEnvironmentsTab from "./hooks/useEnvironmentsTab";
import useSimulationAccess from "./hooks/useSimulationAccess";
import ViewerLock from "./components/ViewerLock";
import { resetEnvironmentsEntryState } from "./store/useEnvironmentsStore";
import MyEnvironmentsTab from "./MyEnvironmentsTab";
import {
  useListedEnvironmentsTotal,
  useMyEnvironments,
} from "src/api/simulate-environments/environments";
import { DEFAULT_PAGE_SIZE } from "./myEnvironments.constants";
import PersonasTab from "./PersonasTab";
import BuildEnvironmentDrawer from "./buildDrawer/BuildEnvironmentDrawer";
import {
  BUILD_AGENT_TYPE_PARAM,
  BUILD_PARAM,
  REPLACES_PARAM,
  buildDraftKey,
  clearBuildDrafts,
} from "./buildDrawer/buildDraft";
import DraftStrip from "src/sections/agent-playground/connect/DraftStrip";
import DiscardChangesDialog from "src/sections/agent-playground/connect/DiscardChangesDialog";
import {
  connectDraftRow,
  readConnectDraft,
  useDraftsVersion,
} from "src/sections/agent-playground/connect/connectDraft";
import {
  GITHUB_SOURCE,
  UPLOAD_SOURCE,
} from "src/sections/agent-playground/connect/connectSources";
import AcquisitionPill from "./catalogue/AcquisitionPill";
import {
  CATALOGUE_SOURCE_KIND,
  CATALOGUE_VIEW_VALUE,
  benchmarkIdForEntry,
  clearCatalogueFilters,
  exitCatalogueParams,
  resolvePrimaryAction,
  writeCatalogueParams,
} from "./catalogue/catalogueParams";
import { ENTRY_TAB, ENVIRONMENTS_HEADER } from "./environmentOptions";
import { BENCHMARK_COPY } from "./benchmarks/benchmarkCopy";
import {
  readReturnToIssue,
  saveReturnToIssue,
} from "./workspace/returnToIssue";

// The build drawer's code ways keep the connect flow's draft; the open one is
// in the drawer, not the strip.
const buildDraftRows = (openWay) =>
  [UPLOAD_SOURCE, GITHUB_SOURCE]
    .filter((way) => way !== openWay)
    .map((way) =>
      connectDraftRow(way, readConnectDraft(way, buildDraftKey(way, "flow"))),
    )
    .filter(Boolean);

const TAB_SX = {
  minWidth: 0,
  px: 0.75,
  "&:not(:last-of-type)": { mr: 2.5 },
  color: "text.secondary",
  "&.Mui-selected": { color: "text.primary" },
};

const TAB_PANELS = {
  [ENTRY_TAB.MY]: MyEnvironmentsTab,
  [ENTRY_TAB.PERSONAS]: PersonasTab,
};

function MyEnvironmentsLabel({ total, isSuccess }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.75} component="span">
      <span>My environments</span>
      {isSuccess && (
        <Box
          component="span"
          sx={{
            typography: "s2",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {total}
        </Box>
      )}
    </Stack>
  );
}
MyEnvironmentsLabel.propTypes = {
  total: PropTypes.number,
  isSuccess: PropTypes.bool,
};

// A New build link's params belong to the way it opened, so they go when it does.
const dropNewBuildParams = (q) => {
  q.delete(REPLACES_PARAM);
  q.delete(BUILD_AGENT_TYPE_PARAM);
  return q;
};

export default function EnvironmentsHome() {
  const { tab, setTab, opensBuild } = useEnvironmentsTab();
  const { canEdit } = useSimulationAccess();
  const TabPanel = TAB_PANELS[tab];
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const buildWay = params.get(BUILD_PARAM);
  const isCatalogueView = params.get("view") === CATALOGUE_VIEW_VALUE;
  const drawerOpen = buildWay !== null || isCatalogueView;
  // "My Environments 37": how many there are in all, read from whichever page
  // of the list loaded last. On Personas, where no list is shown, it loads the
  // first page itself.
  useMyEnvironments({
    page: 0,
    pageSize: DEFAULT_PAGE_SIZE,
    enabled: tab !== ENTRY_TAB.MY,
  });
  const listed = useListedEnvironmentsTotal();
  const totalEnvironments = listed.total ?? 0;
  // When My environments is empty, the build catalog renders directly inside the
  // tab so the top-right Build environment CTA is hidden until the first
  // environment exists.
  const hideHeaderBuildButton =
    tab === ENTRY_TAB.MY &&
    (listed.total !== null ? totalEnvironments === 0 : !listed.isError);
  useDraftsVersion();
  const [discardWay, setDiscardWay] = useState(null);
  const [initialContainerImage, setInitialContainerImage] = useState(
    () => location.state?.initialContainerImage || null,
  );

  useEffect(() => {
    if (location.state?.initialContainerImage) {
      setInitialContainerImage(location.state.initialContainerImage);
    }
  }, [location.key, location.state]);

  const setBuildWay = useCallback(
    (next) =>
      setParams(
        (current) => {
          const q = new URLSearchParams(current);
          const way = q.get(BUILD_PARAM);
          // The drawer passes through "" while it opens, so only a switch between two ways counts.
          if (next && way && next !== way) dropNewBuildParams(q);
          if (next === null) q.delete(BUILD_PARAM);
          else q.set(BUILD_PARAM, next);
          return q;
        },
        { replace: true },
      ),
    [setParams],
  );

  const openCatalogue = useCallback(
    (patch) =>
      setParams(
        (current) => {
          const opts =
            patch &&
            typeof patch === "object" &&
            !("nativeEvent" in patch) &&
            !("target" in patch)
              ? patch
              : {};
          const { from = "build", ...rest } = opts;
          const q = dropNewBuildParams(new URLSearchParams(current));
          q.delete(BUILD_PARAM);
          q.set("view", CATALOGUE_VIEW_VALUE);
          q.set("from", from);
          return writeCatalogueParams(q, rest);
        },
        { replace: true },
      ),
    [setParams],
  );

  const handleOpenAcquiringEntry = useCallback(
    (entry) => {
      if (!entry) return;
      const isImport =
        entry.acquisition?.kind === "benchmark_import" ||
        resolvePrimaryAction(entry) === "import_benchmark";
      if (isImport) {
        openCatalogue({
          from: "pill",
          source: CATALOGUE_SOURCE_KIND.PUBLIC_BENCHMARK,
          import: benchmarkIdForEntry(entry) || "",
          import_id: entry.acquisition?.id || "",
        });
        return;
      }
      setParams(
        (current) => {
          const cleared = clearCatalogueFilters(
            dropNewBuildParams(new URLSearchParams(current)),
          );
          cleared.delete(BUILD_PARAM);
          cleared.set("view", CATALOGUE_VIEW_VALUE);
          cleared.set("from", "pill");
          return writeCatalogueParams(cleared, { entry: entry.entry_key });
        },
        { replace: true },
      );
    },
    [openCatalogue],
  );

  const backToBuild = useCallback(
    () =>
      setParams(
        (current) => {
          const next = exitCatalogueParams(current);
          next.set(BUILD_PARAM, "");
          return next;
        },
        { replace: true },
      ),
    [setParams],
  );

  const closeDrawer = useCallback(
    () =>
      setParams(
        (current) => {
          const next = dropNewBuildParams(exitCatalogueParams(current));
          next.delete(BUILD_PARAM);
          return next;
        },
        { replace: true },
      ),
    [setParams],
  );

  // Capture return-to-issue context when navigated here from Error Feed's
  // NoEnvironment step, then keep the URL clean.
  const returnToIssue = params.get("returnToIssue");
  const returnProjectId = params.get("returnProjectId");
  useEffect(() => {
    if (!returnToIssue) return;
    const existing = readReturnToIssue();
    saveReturnToIssue({
      clusterId: returnToIssue,
      projectId: returnProjectId,
      title: existing?.clusterId === returnToIssue ? existing.title : null,
    });
    setParams(
      (current) => {
        const q = new URLSearchParams(current);
        q.delete("returnToIssue");
        q.delete("returnProjectId");
        return q;
      },
      { replace: true },
    );
  }, [returnToIssue, returnProjectId, setParams]);

  // A link to the old Build tab opens the drawer over My Environments.
  useEffect(() => {
    if (!opensBuild) return;
    setParams(
      (current) => {
        const q = new URLSearchParams(current);
        q.set("tab", ENTRY_TAB.MY);
        q.set(BUILD_PARAM, q.get(BUILD_PARAM) || "");
        return q;
      },
      { replace: true },
    );
  }, [opensBuild, setParams]);

  const onTabChange = (next) => {
    // Keeps the event the old Personas menu item fired.
    if (next === ENTRY_TAB.PERSONAS) {
      trackEvent(Events.navigationPersonasClicked, {
        [PropertyName.click]: true,
      });
    }
    setTab(next);
  };

  // The draft must survive the hop to the workspace, so each visit starts clean
  // on mount instead of clearing on unmount. Only the entry/build slice is
  // cleared — adopted workspaces persist.
  useEffect(() => {
    resetEnvironmentsEntryState();
  }, []);

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      <PageHeader
        sx={{ px: 3, pt: 2, mb: 1.5, flexShrink: 0 }}
        title={ENVIRONMENTS_HEADER.title}
        description={
          tab === ENTRY_TAB.PERSONAS
            ? ENVIRONMENTS_HEADER.personasSubtitle
            : ENVIRONMENTS_HEADER.subtitle
        }
        actions={
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <ViewerLock locked={!canEdit} title={BENCHMARK_COPY.viewerImport}>
              <Button
                size="small"
                variant="outlined"
                disabled={!canEdit}
                startIcon={<Iconify icon="solar:import-linear" width={13} />}
                onClick={() =>
                  openCatalogue({
                    source: CATALOGUE_SOURCE_KIND.PUBLIC_BENCHMARK,
                    from: "import",
                  })
                }
                sx={{ color: "text.primary", borderColor: "divider" }}
              >
                {BENCHMARK_COPY.importButton}
              </Button>
            </ViewerLock>
            {!hideHeaderBuildButton && (
              <Button
                size="small"
                variant="contained"
                color="primary"
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={13} />
                }
                onClick={() => setBuildWay("")}
              >
                Build environment
              </Button>
            )}
          </Stack>
        }
      />

      <DraftStrip
        sx={{ px: 3, mb: 1.5 }}
        rows={buildDraftRows(drawerOpen ? buildWay : null).map((row) => ({
          ...row,
          onOpen: () => setBuildWay(row.key),
          onDiscard: () => setDiscardWay(row.key),
        }))}
      />
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1.5}
        sx={{
          px: 3,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Tabs
          sx={{ boxShadow: "none" }}
          value={tab}
          onChange={(_, v) => onTabChange(v)}
        >
          <Tab
            value={ENTRY_TAB.MY}
            disableRipple
            label={
              <MyEnvironmentsLabel
                total={totalEnvironments}
                isSuccess={listed.total !== null}
              />
            }
            sx={TAB_SX}
          />
          <Tab
            value={ENTRY_TAB.PERSONAS}
            disableRipple
            label="Personas"
            sx={TAB_SX}
          />
        </Tabs>
        <AcquisitionPill onSelectEntry={handleOpenAcquiringEntry} />
      </Stack>

      <TabPanel
        onBuild={() => setBuildWay("")}
        onPickWay={setBuildWay}
        onBrowseCatalogue={openCatalogue}
        drawerOpen={drawerOpen}
      />
      <BuildEnvironmentDrawer
        open={drawerOpen}
        way={buildWay}
        catalogueOpen={isCatalogueView}
        onWayChange={setBuildWay}
        onBrowseCatalogue={openCatalogue}
        onBackFromCatalogue={
          params.get("from") === "import" || params.get("from") === "pill"
            ? closeDrawer
            : backToBuild
        }
        initialContainerImage={buildWay !== null ? initialContainerImage : null}
        onClose={() => {
          setInitialContainerImage(null);
          closeDrawer();
        }}
      />
      <DiscardChangesDialog
        open={!!discardWay}
        onCancel={() => setDiscardWay(null)}
        onDiscard={() => {
          clearBuildDrafts(discardWay);
          setDiscardWay(null);
        }}
      />
    </Box>
  );
}
