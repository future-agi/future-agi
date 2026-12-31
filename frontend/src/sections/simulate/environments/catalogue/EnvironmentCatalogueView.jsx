import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { alpha } from "@mui/material/styles";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  InputBase,
  MenuItem,
  Pagination,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyContent from "src/components/empty-content";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import {
  useHarnessCatalogue,
  useRecordCatalogueInterest,
} from "src/api/harness/releases";
import { ENV_HUB_COMMUNITY_MODERATION_ACTION } from "src/api/env-hub/moderation";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import ViewerLock from "../components/ViewerLock";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { BTN_SX, OUTLINED_BTN_SX, T12, T14 } from "../buildDrawer/drawerStyles";
import ImportBenchmarkDialog from "../benchmarks/ImportBenchmarkDialog";
import AcquisitionPill from "./AcquisitionPill";
import AddOpenEnvironmentDialog from "./AddOpenEnvironmentDialog";
import CatalogueCard from "./CatalogueCard";
import CatalogueEntryDrawer from "./CatalogueEntryDrawer";
import {
  CATALOGUE_FILTER_SPECS,
  CATALOGUE_PAGE_SIZE,
  CATALOGUE_SORT_OPTIONS,
  CATALOGUE_SOURCE_KIND,
  DEFAULT_SORT,
  benchmarkIdForEntry,
  buildActiveFilterChips,
  clearCatalogueFilters,
  labelForFilterValue,
  readCatalogueOverlayParams,
  readCatalogueParams,
  resolveCataloguePollInterval,
  resolvePrimaryAction,
  writeCatalogueParams,
} from "./catalogueParams";

const SEARCH_DEBOUNCE_MS = 250;

const SELECT_SX = {
  height: 32,
  flexShrink: 0,
  ...T12,
  "& .MuiSelect-select": {
    ...T12,
    fontWeight: 500,
    py: 0.5,
    display: "flex",
    alignItems: "center",
    gap: 0.5,
  },
};

/**
 * Full T29 Environment Catalogue view: searchable, 7-facet filterable + sortable gallery
 * backed by `/simulate/api/harness-releases/catalogue/` with lossless URL state,
 * removable filter chips, OpenReward/GitHub link submission,
 * demand tracking, and ready-environment detail drawer.
 */
export default function EnvironmentCatalogueView({
  onBack,
  backLabel = "Back to environments",
  onClose,
  inDrawer = false,
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const { canEdit, canUnlockVersion: canPublish } = useSimulationAccess();

  const filters = useMemo(
    () => readCatalogueParams(searchParams),
    [searchParams],
  );
  const overlayParams = useMemo(
    () => readCatalogueOverlayParams(searchParams),
    [searchParams],
  );
  const catalogueQueryParams = useMemo(
    () => ({ ...filters, page_size: CATALOGUE_PAGE_SIZE }),
    [filters],
  );
  const { data, isLoading, isFetching, error, refetch } = useHarnessCatalogue(
    catalogueQueryParams,
    { refetchInterval: resolveCataloguePollInterval },
  );
  const interestMutation = useRecordCatalogueInterest();

  const [searchInput, setSearchInput] = useState(filters.q);
  const [requestingKey, setRequestingKey] = useState(null);
  const [drawerMeta, setDrawerMeta] = useState(null);
  const [addOpen, setAddOpen] = useState(false);
  const [highlightedKey, setHighlightedKey] = useState(null);
  const [highlightedHubRef, setHighlightedHubRef] = useState(null);
  const [addedBanner, setAddedBanner] = useState(null);
  const [forkedBanner, setForkedBanner] = useState(null);
  const [moderatedBanner, setModeratedBanner] = useState(null);
  const cardRefs = useRef(new Map());
  const scrolledHighlightRef = useRef(null);

  const results = useMemo(
    () => (Array.isArray(data?.results) ? data.results : []),
    [data],
  );
  const facets = useMemo(() => data?.facets || {}, [data]);
  const privateRegistryEnabled = Boolean(data?.features?.private_registry);
  const communityHubEnabled = Boolean(data?.features?.community_hub);
  const total = typeof data?.total === "number" ? data.total : results.length;
  const filteredTotal =
    typeof data?.filtered_total === "number"
      ? data.filtered_total
      : results.length;
  const totalPages =
    typeof data?.total_pages === "number" && data.total_pages >= 1
      ? data.total_pages
      : Math.max(1, Math.ceil(filteredTotal / CATALOGUE_PAGE_SIZE));

  const activeChips = useMemo(
    () => buildActiveFilterChips(filters, facets),
    [filters, facets],
  );
  const hasActiveFilters = activeChips.length > 0;
  const currentPage = filters.page;
  const isPageOutOfRange =
    results.length === 0 &&
    currentPage > totalPages &&
    (filteredTotal > 0 || !hasActiveFilters);
  const showPagination = totalPages > 1 || currentPage > 1;

  const updateParams = useCallback(
    (patch) => {
      setHighlightedKey(null);
      setHighlightedHubRef(null);
      setAddedBanner(null);
      setForkedBanner(null);
      setModeratedBanner(null);
      setSearchParams((current) => writeCatalogueParams(current, patch), {
        replace: true,
      });
    },
    [setSearchParams],
  );

  // Sync local search box when URL search changes externally (chip remove, clear all, back).
  useEffect(() => {
    setSearchInput(filters.q);
  }, [filters.q]);

  // Debounce typing into the search box so URL & API queries don't fire per keystroke.
  useEffect(() => {
    if (searchInput === filters.q) return undefined;
    const timer = setTimeout(() => {
      updateParams({ q: searchInput });
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [searchInput, filters.q, updateParams]);

  const highlightedEntryKey = useMemo(() => {
    if (highlightedKey) return highlightedKey;
    if (!highlightedHubRef) return null;
    return (
      results.find((entry) => entry.hub_ref === highlightedHubRef)?.entry_key ||
      null
    );
  }, [highlightedKey, highlightedHubRef, results]);

  // Scroll the newly highlighted card into view once per highlight.
  useEffect(() => {
    if (!highlightedEntryKey) {
      scrolledHighlightRef.current = null;
      return;
    }
    if (scrolledHighlightRef.current === highlightedEntryKey) return;
    const node = cardRefs.current.get(highlightedEntryKey);
    if (node) {
      node.scrollIntoView?.({ block: "nearest" });
      scrolledHighlightRef.current = highlightedEntryKey;
    }
  }, [highlightedEntryKey, results]);

  const handleClearFilters = useCallback(() => {
    setSearchInput("");
    setHighlightedKey(null);
    setHighlightedHubRef(null);
    setAddedBanner(null);
    setForkedBanner(null);
    setModeratedBanner(null);
    setSearchParams((current) => clearCatalogueFilters(current), {
      replace: true,
    });
  }, [setSearchParams]);

  const handleRemoveChip = useCallback(
    (key) => {
      if (key === "q") setSearchInput("");
      updateParams({ [key]: key === "q" ? "" : "all" });
    },
    [updateParams],
  );

  const handleRequestInterest = useCallback(
    async (entryKey) => {
      if (!canEdit || !entryKey) return;
      setRequestingKey(entryKey);
      try {
        await interestMutation.mutateAsync({ entry_key: entryKey });
      } catch (requestError) {
        enqueueSnackbar(errorMessage(requestError), { variant: "error" });
      } finally {
        setRequestingKey((current) => (current === entryKey ? null : current));
      }
    },
    [canEdit, interestMutation],
  );

  const handleOpenEntry = useCallback(
    (entry, tab = "world") => {
      if (!entry) return;
      const isBenchmarkImport =
        tab === "import" ||
        resolvePrimaryAction(entry) === "import_benchmark" ||
        entry.acquisition?.kind === "benchmark_import";
      if (isBenchmarkImport) {
        const benchmarkId = benchmarkIdForEntry(entry);
        const importId =
          entry.acquisition?.kind === "benchmark_import"
            ? entry.acquisition.id || ""
            : "";
        setDrawerMeta(null);
        setSearchParams(
          (current) =>
            writeCatalogueParams(current, {
              entry: "",
              import: benchmarkId || "",
              import_id: importId,
            }),
          { replace: true },
        );
        return;
      }
      setDrawerMeta({
        entryKey: entry.entry_key,
        tab,
        fallbackEntry: entry,
      });
      setSearchParams(
        (current) =>
          writeCatalogueParams(current, {
            entry: entry.entry_key,
            import: "",
            import_id: "",
          }),
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const handleCloseDrawer = useCallback(() => {
    setDrawerMeta(null);
    setSearchParams(
      (current) => writeCatalogueParams(current, { entry: "" }),
      { replace: true },
    );
  }, [setSearchParams]);

  const handleCloseImportDialog = useCallback(() => {
    setSearchParams(
      (current) =>
        writeCatalogueParams(current, { import: "", import_id: "" }),
      { replace: true },
    );
    refetch();
  }, [setSearchParams, refetch]);

  const handleOpenEnvAdded = useCallback(
    (entry, created) => {
      if (!entry) return;
      const targetSource = entry.source_kind || "open_environments";
      setSearchInput("");
      setDrawerMeta({
        entryKey: entry.entry_key,
        tab: "world",
        fallbackEntry: entry,
      });
      setSearchParams(
        (current) =>
          writeCatalogueParams(clearCatalogueFilters(current), {
            source: targetSource,
            entry: entry.entry_key,
            import: "",
            import_id: "",
          }),
        { replace: true },
      );
      setHighlightedKey(entry.entry_key);
      setHighlightedHubRef(null);
      setAddedBanner({ entry, created });
      setForkedBanner(null);
      setModeratedBanner(null);
    },
    [setSearchParams],
  );

  const handleEntryForked = useCallback(
    (forkResult) => {
      if (!forkResult) return;
      setHighlightedKey(null);
      setHighlightedHubRef(forkResult.ref || null);
      setAddedBanner(null);
      setForkedBanner(forkResult);
      setModeratedBanner(null);
      refetch();
    },
    [refetch],
  );

  const handleEntryModerated = useCallback(
    (moderationResult) => {
      if (!moderationResult) return;
      setAddedBanner(null);
      setForkedBanner(null);
      setModeratedBanner(moderationResult);
      if (
        moderationResult.action ===
          ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE ||
        moderationResult.action === ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE
      ) {
        handleCloseDrawer();
      }
    },
    [handleCloseDrawer],
  );

  const handleViewOrganizationCatalogue = useCallback(
    (forkResult) => {
      setDrawerMeta(null);
      setSearchInput("");
      setSearchParams(
        (current) =>
          writeCatalogueParams(clearCatalogueFilters(current), {
            source: CATALOGUE_SOURCE_KIND.ORGANIZATION,
            entry: "",
            import: "",
            import_id: "",
          }),
        { replace: true },
      );
      scrolledHighlightRef.current = null;
      setHighlightedKey(null);
      setHighlightedHubRef(forkResult?.ref || null);
      setAddedBanner(null);
      setForkedBanner(forkResult || null);
      setModeratedBanner(null);
    },
    [setSearchParams],
  );

  const handleUseAddedEntry = useCallback(
    (forkResult) => {
      const matched = forkResult?.ref
        ? results.find((entry) => entry.hub_ref === forkResult.ref)
        : null;
      if (matched && matched.can_run && matched.release) {
        handleOpenEntry(matched, "start");
        return;
      }
      handleViewOrganizationCatalogue(forkResult);
    },
    [results, handleOpenEntry, handleViewOrganizationCatalogue],
  );

  const handleSelectAcquisition = useCallback(
    (entry) => {
      if (!entry) return;
      const isImport =
        entry.acquisition?.kind === "benchmark_import" ||
        resolvePrimaryAction(entry) === "import_benchmark";
      handleOpenEntry(entry, isImport ? "import" : "world");
    },
    [handleOpenEntry],
  );

  const forkedEntry = useMemo(() => {
    if (!forkedBanner?.ref) return null;
    return results.find((entry) => entry.hub_ref === forkedBanner.ref) || null;
  }, [forkedBanner, results]);

  const activeEntryKey = overlayParams.entry || null;
  const matchedInPageOrMeta = useMemo(() => {
    if (!activeEntryKey) return null;
    return (
      results.find((entry) => entry.entry_key === activeEntryKey) ||
      (drawerMeta?.entryKey === activeEntryKey
        ? drawerMeta.fallbackEntry
        : null) ||
      null
    );
  }, [activeEntryKey, drawerMeta, results]);

  const acquiringFallbackQuery = useHarnessCatalogue(
    { acquiring: true },
    { enabled: Boolean(activeEntryKey && !matchedInPageOrMeta) },
  );

  const selectedEntry = useMemo(() => {
    if (!activeEntryKey) return null;
    if (matchedInPageOrMeta) return matchedInPageOrMeta;
    const acquiringResults = Array.isArray(acquiringFallbackQuery.data?.results)
      ? acquiringFallbackQuery.data.results
      : [];
    return (
      acquiringResults.find((entry) => entry.entry_key === activeEntryKey) ||
      null
    );
  }, [activeEntryKey, matchedInPageOrMeta, acquiringFallbackQuery.data]);

  const selectedEntryTab = useMemo(() => {
    if (drawerMeta?.entryKey === activeEntryKey && drawerMeta.tab) {
      return drawerMeta.tab;
    }
    return selectedEntry?.can_run ? "start" : "world";
  }, [activeEntryKey, drawerMeta, selectedEntry?.can_run]);

  const importDialogOpen = Boolean(
    overlayParams.import || overlayParams.import_id,
  );

  const countText =
    isLoading || (error && !data)
      ? null
      : hasActiveFilters
        ? `${filteredTotal} of ${total} environments`
        : `${total} ${total === 1 ? "environment" : "environments"}`;

  return (
    <Box
      data-catalogue-surface={inDrawer ? "drawer" : "page"}
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        spacing={1.5}
        sx={{
          px: 3,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1.5}
          flexWrap="wrap"
          useFlexGap
          sx={{ flex: 1, minWidth: 0 }}
        >
          <Stack
            direction="row"
            alignItems="flex-start"
            spacing={1.25}
            sx={{ flex: "1 1 260px", minWidth: 0 }}
          >
            <IconButton
              aria-label={backLabel}
              size="small"
              onClick={onBack}
              sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
            >
              <Iconify icon="solar:alt-arrow-left-linear" width={16} />
            </IconButton>
            <Box minWidth={0}>
              <Stack direction="row" alignItems="center" spacing={0.75}>
                <Typography
                  component={inDrawer ? "h2" : "h1"}
                  sx={{ ...T14, fontWeight: 600 }}
                >
                  Catalogue
                </Typography>
                {!isLoading && !error && (
                  <Box
                    component="span"
                    sx={{
                      ...T14,
                      color: "text.secondary",
                      fontWeight: 500,
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {total}
                  </Box>
                )}
              </Stack>
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                Find every environment we can run, and see at a glance which
                ones run here.
              </Typography>
            </Box>
          </Stack>

          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <AcquisitionPill onSelectEntry={handleSelectAcquisition} />
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={!canEdit}
                startIcon={
                  <Iconify icon="solar:link-round-linear" width={13} />
                }
                onClick={() => setAddOpen(true)}
                sx={{ ...OUTLINED_BTN_SX, borderColor: "divider" }}
              >
                Add open environment
              </Button>
            </ViewerLock>
          </Stack>
        </Stack>

        {onClose && (
          <IconButton
            aria-label="Close"
            size="small"
            onClick={onClose}
            sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        )}
      </Stack>

      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 3, py: 2 }}>
        <Stack spacing={2}>
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{
                px: 1.25,
                height: 32,
                minWidth: 240,
                flex: "1 1 260px",
                maxWidth: 360,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                bgcolor: "background.paper",
                "&:focus-within": {
                  borderColor: (t) => alpha(t.palette.text.primary, 0.4),
                },
              }}
            >
              <Iconify
                icon="solar:magnifer-linear"
                width={13}
                sx={{ color: "text.disabled", flexShrink: 0 }}
              />
              <InputBase
                value={searchInput}
                onChange={(event) => setSearchInput(event.target.value)}
                placeholder="Search environments, tasks, domains or tools"
                inputProps={{ "aria-label": "Search catalogue" }}
                sx={{ ...T12, flex: 1 }}
              />
              {searchInput && (
                <IconButton
                  size="small"
                  aria-label="Clear search"
                  onClick={() => {
                    setSearchInput("");
                    updateParams({ q: "" });
                  }}
                  sx={{ p: 0.25, color: "text.disabled" }}
                >
                  <Iconify icon="solar:close-circle-linear" width={13} />
                </IconButton>
              )}
            </Stack>

            {CATALOGUE_FILTER_SPECS.map((spec) => {
              const value = filters[spec.key];
              const facetOptions = Array.isArray(facets[spec.key])
                ? facets[spec.key]
                : [];
              const hasValueOption =
                value === "all" ||
                facetOptions.some((option) => option.value === value);
              const options = hasValueOption
                ? facetOptions
                : [
                    ...facetOptions,
                    {
                      value,
                      label: labelForFilterValue(spec.key, value, facets),
                      count: 0,
                    },
                  ];

              return (
                <Select
                  key={spec.key}
                  size="small"
                  value={value}
                  onChange={(event) =>
                    updateParams({ [spec.key]: event.target.value })
                  }
                  inputProps={{ "aria-label": spec.label }}
                  SelectDisplayProps={{ "aria-label": spec.label }}
                  renderValue={(selected) =>
                    selected === "all"
                      ? spec.label
                      : `${spec.label}: ${labelForFilterValue(spec.key, selected, facets)}`
                  }
                  sx={SELECT_SX}
                >
                  <MenuItem value="all" sx={T12}>
                    {spec.allLabel}
                  </MenuItem>
                  {options.map((option) => (
                    <MenuItem
                      key={option.value}
                      value={option.value}
                      sx={{ ...T12, gap: 1.5 }}
                    >
                      <Box component="span" sx={{ flex: 1 }}>
                        {option.label}
                      </Box>
                      {typeof option.count === "number" && (
                        <Box
                          component="span"
                          sx={{
                            color: "text.disabled",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {option.count}
                        </Box>
                      )}
                    </MenuItem>
                  ))}
                </Select>
              );
            })}

            <Select
              size="small"
              value={filters.sort}
              onChange={(event) => updateParams({ sort: event.target.value })}
              inputProps={{ "aria-label": "Sort" }}
              SelectDisplayProps={{ "aria-label": "Sort" }}
              renderValue={(selected) =>
                `Sort: ${labelForFilterValue("sort", selected || DEFAULT_SORT, facets)}`
              }
              sx={SELECT_SX}
            >
              {CATALOGUE_SORT_OPTIONS.map((option) => (
                <MenuItem key={option.value} value={option.value} sx={T12}>
                  {option.label}
                </MenuItem>
              ))}
            </Select>

            {(countText || (isFetching && !isLoading)) && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{ ml: "auto", flexShrink: 0 }}
              >
                {isFetching && !isLoading && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    role="status"
                  >
                    <CircularProgress
                      size={12}
                      aria-label="Updating catalogue"
                    />
                    <Typography
                      component="span"
                      sx={{ ...T12, color: "text.tertiary" }}
                    >
                      Updating…
                    </Typography>
                  </Stack>
                )}
                {countText && (
                  <Typography
                    sx={{
                      ...T12,
                      color: "text.secondary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {countText}
                  </Typography>
                )}
              </Stack>
            )}
          </Stack>

          {activeChips.length > 0 && (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
              aria-label="Active filters"
            >
              {activeChips.map((chip) => (
                <Chip
                  key={chip.key}
                  size="small"
                  variant="outlined"
                  label={`${chip.label}: ${chip.valueLabel}`}
                  onDelete={() => handleRemoveChip(chip.key)}
                  sx={{ borderColor: "divider" }}
                />
              ))}
              <Button
                size="small"
                color="inherit"
                onClick={handleClearFilters}
                sx={{ ...BTN_SX, color: "text.secondary" }}
              >
                Clear all
              </Button>
            </Stack>
          )}

          {addedBanner && (
            <Alert
              severity="info"
              closeText="Dismiss"
              onClose={() => {
                setAddedBanner(null);
                setHighlightedKey(null);
              }}
              sx={{ ...T12 }}
            >
              {addedBanner.created
                ? `${addedBanner.entry.name} was added as Discovered · Unsupported. It cannot run until an adapter is verified.`
                : `${addedBanner.entry.name} is already in the catalogue as ${addedBanner.entry.support_label}.`}
            </Alert>
          )}

          {forkedBanner && (
            <Alert
              severity="info"
              closeText="Dismiss"
              data-testid="catalogue-forked-banner"
              onClose={() => {
                setForkedBanner(null);
                setHighlightedHubRef(null);
              }}
              sx={{
                ...T12,
                "& .MuiAlert-message": {
                  flex: 1,
                  minWidth: 0,
                  overflowWrap: "anywhere",
                },
              }}
            >
              <Stack
                direction={{ xs: "column", sm: "row" }}
                alignItems={{ xs: "flex-start", sm: "center" }}
                justifyContent="space-between"
                spacing={1}
              >
                <Box component="span" sx={{ minWidth: 0 }}>
                  {`${forkedBanner.title || forkedBanner.ref} (${forkedBanner.ref}) was added to your environments.`}
                </Box>
                {forkedEntry && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    onClick={() => handleOpenEntry(forkedEntry, "start")}
                    sx={{
                      ...OUTLINED_BTN_SX,
                      borderColor: "divider",
                      flexShrink: 0,
                    }}
                  >
                    Open environment
                  </Button>
                )}
              </Stack>
            </Alert>
          )}

          {moderatedBanner && (
            <Alert
              severity="info"
              closeText="Dismiss"
              data-testid="catalogue-moderated-banner"
              onClose={() => setModeratedBanner(null)}
              sx={{ ...T12 }}
            >
              {moderatedBanner.action ===
              ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE
                ? `${moderatedBanner.ref} was quarantined${moderatedBanner.category ? ` (${moderatedBanner.category})` : ""}.`
                : moderatedBanner.action ===
                    ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE
                  ? `${moderatedBanner.ref} was removed${moderatedBanner.category ? ` (${moderatedBanner.category})` : ""}.`
                  : `${moderatedBanner.ref} was restored to the catalogue.`}
            </Alert>
          )}

          {isLoading ? (
            <ContentSkeleton variant="panel" label="Loading catalogue" />
          ) : error && !data ? (
            <ErrorState
              title="Couldn't load the catalogue"
              detail={errorMessage(error)}
              onRetry={() => refetch()}
              sx={{ height: "auto", flexGrow: 0, py: 4 }}
            />
          ) : (
            <>
              {results.length > 0 ? (
                <Box
                  component="ul"
                  aria-label="Catalogue environments"
                  sx={{
                    listStyle: "none",
                    m: 0,
                    p: 0,
                    display: "grid",
                    gap: 1.5,
                    gridTemplateColumns: {
                      xs: "1fr",
                      sm: "repeat(2, minmax(0, 1fr))",
                      lg: "repeat(3, minmax(0, 1fr))",
                    },
                  }}
                >
                  {results.map((entry) => (
                    <CatalogueCard
                      key={entry.entry_key}
                      ref={(node) => {
                        if (node) cardRefs.current.set(entry.entry_key, node);
                        else cardRefs.current.delete(entry.entry_key);
                      }}
                      entry={entry}
                      highlighted={
                        entry.entry_key === highlightedKey ||
                        (Boolean(highlightedHubRef) &&
                          entry.hub_ref === highlightedHubRef)
                      }
                      canEdit={canEdit}
                      isRequesting={requestingKey === entry.entry_key}
                      onOpen={handleOpenEntry}
                      onRequestInterest={handleRequestInterest}
                    />
                  ))}
                </Box>
              ) : (
                <EmptyContent
                  title={
                    isPageOutOfRange
                      ? "No environments on this page"
                      : hasActiveFilters
                        ? "No environments match these filters"
                        : "No environments in the catalogue yet"
                  }
                  description={
                    isPageOutOfRange
                      ? `Page ${currentPage} is past the last page (${totalPages}).`
                      : undefined
                  }
                  sx={{ height: "auto", flexGrow: 0, py: 4 }}
                  action={
                    isPageOutOfRange ? (
                      <Stack
                        direction="row"
                        spacing={1}
                        justifyContent="center"
                      >
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => updateParams({ page: 1 })}
                          sx={OUTLINED_BTN_SX}
                        >
                          Back to page 1
                        </Button>
                        {hasActiveFilters && (
                          <Button
                            size="small"
                            variant="outlined"
                            onClick={handleClearFilters}
                            sx={OUTLINED_BTN_SX}
                          >
                            Clear filters
                          </Button>
                        )}
                      </Stack>
                    ) : hasActiveFilters ? (
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={handleClearFilters}
                        sx={{ ...OUTLINED_BTN_SX, mt: 1.5 }}
                      >
                        Clear filters
                      </Button>
                    ) : null
                  }
                />
              )}
              {showPagination && (
                <Stack alignItems="center" sx={{ pt: 1, pb: 0.5 }}>
                  <Pagination
                    count={totalPages}
                    page={Math.min(currentPage, totalPages)}
                    size="small"
                    shape="rounded"
                    onChange={(_, nextPage) => updateParams({ page: nextPage })}
                    aria-label="Catalogue pagination"
                  />
                </Stack>
              )}
            </>
          )}
        </Stack>
      </Box>

      <CatalogueEntryDrawer
        entry={selectedEntry}
        initialTab={selectedEntryTab}
        onClose={handleCloseDrawer}
        onRequestInterest={handleRequestInterest}
        requestingKey={requestingKey}
        canEdit={canEdit}
        canPublish={canPublish}
        privateRegistryEnabled={privateRegistryEnabled}
        communityHubEnabled={communityHubEnabled}
        onForked={handleEntryForked}
        onUseAdded={handleUseAddedEntry}
        onModerated={handleEntryModerated}
        onPrepared={() => refetch()}
        onViewOrganizationCatalogue={handleViewOrganizationCatalogue}
      />

      <ImportBenchmarkDialog
        open={importDialogOpen}
        initialBenchmarkId={overlayParams.import || null}
        initialImportId={overlayParams.import_id || null}
        onClose={handleCloseImportDialog}
      />

      <AddOpenEnvironmentDialog
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onAdded={handleOpenEnvAdded}
      />
    </Box>
  );
}

EnvironmentCatalogueView.propTypes = {
  onBack: PropTypes.func.isRequired,
  backLabel: PropTypes.string,
  onClose: PropTypes.func,
  inDrawer: PropTypes.bool,
};
