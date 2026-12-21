import { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  InputAdornment,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  BENCHMARK_CATEGORIES,
  BENCHMARK_COPY,
  categoryLabelOf,
  graderLabelOf,
  inferBenchmarkCategory,
  sourceModeLabelOf,
  splitsSummaryOf,
} from "./benchmarkCopy";
import { ImportOutcomeSummary } from "./ImportExplainer";

function BenchmarkChoiceCard({ entry, selected, hiddenByFilter = false }) {
  const needsAccess = entry.accessStatus === "needs_access";
  const comingSoon = entry.accessStatus === "coming_soon";
  const unavailable = needsAccess || comingSoon;
  const splitsLine = splitsSummaryOf(entry.defaultSplits, entry.testOnly);
  const sourceLabel = sourceModeLabelOf(entry.sourceMode);
  const graderLabel = graderLabelOf(entry.graderKind, entry.graderLabel);
  const radioId = `benchmark-choice-${entry.id}`;

  return (
    <Box
      component="label"
      htmlFor={radioId}
      sx={{
        display: "block",
        p: 2,
        border: "1px solid",
        borderColor: selected ? "primary.main" : "divider",
        borderRadius: "8px",
        bgcolor: unavailable
          ? "background.neutral"
          : selected
            ? "action.selected"
            : "background.paper",
        opacity: unavailable ? 0.8 : 1,
        cursor: unavailable ? "not-allowed" : "pointer",
        transition: "border-color 120ms ease",
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={1.25}>
        <Radio
          id={radioId}
          size="small"
          value={entry.id}
          disabled={unavailable}
          inputProps={{ "aria-label": `Select ${entry.name}` }}
          sx={{ p: 0.25, mt: 0.125 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            gap={1}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              flexWrap="wrap"
              useFlexGap
            >
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {entry.name}
              </Typography>
              {hiddenByFilter && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={BENCHMARK_COPY.selectedHiddenByFilter}
                />
              )}
              {entry.testOnly && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={BENCHMARK_COPY.testOnlyLabel}
                />
              )}
              {entry.domain && (
                <Chip size="small" variant="outlined" label={entry.domain} />
              )}
            </Stack>

            <StatusBadge
              status={entry.accessLabel}
              label={
                entry.accessLabel ||
                (needsAccess
                  ? "Listed · Needs access"
                  : comingSoon
                    ? "Coming soon"
                    : "Public")
              }
              role={needsAccess ? "warning" : comingSoon ? "info" : "success"}
              variant="badge"
              size="sm"
              dot={false}
              icon={
                needsAccess ? (
                  <Iconify icon="solar:lock-keyhole-linear" width={11} />
                ) : comingSoon ? (
                  <Iconify icon="solar:clock-circle-linear" width={11} />
                ) : (
                  <Iconify icon="solar:globe-linear" width={11} />
                )
              }
            />
          </Stack>

          {entry.description && (
            <Typography
              sx={{
                typography: "s2",
                color: "text.secondary",
                mt: 0.5,
              }}
            >
              {entry.description}
            </Typography>
          )}

          <Stack
            direction="row"
            flexWrap="wrap"
            useFlexGap
            spacing={2}
            sx={{ mt: 1 }}
          >
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500 }}
              >
                Upstream:
              </Box>{" "}
              {entry.upstream}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500 }}
              >
                License:
              </Box>{" "}
              {entry.license}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500 }}
              >
                Grader:
              </Box>{" "}
              {graderLabel}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500 }}
              >
                Splits:
              </Box>{" "}
              {splitsLine}
            </Typography>
            {sourceLabel && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                <Box
                  component="span"
                  sx={{ color: "text.secondary", fontWeight: 500 }}
                >
                  Source:
                </Box>{" "}
                {sourceLabel}
              </Typography>
            )}
          </Stack>

          {unavailable && entry.accessNote && (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              sx={{ mt: 1 }}
            >
              <Iconify
                icon="solar:info-circle-linear"
                width={13}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {entry.accessNote}
              </Typography>
            </Stack>
          )}
          {selected && !unavailable && (
            <ImportOutcomeSummary benchmark={entry} />
          )}
        </Box>
      </Stack>
    </Box>
  );
}

BenchmarkChoiceCard.propTypes = {
  entry: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  hiddenByFilter: PropTypes.bool,
};

/**
 * Step 1 (Screen 2): Choose a public benchmark from the live catalog.
 * Supports instant search and category filter pills across multi-archetype
 * catalogs, keeping any currently selected benchmark pinned when filtered out.
 * Private team benchmarks (`accessStatus === "needs_access"`) show
 * "Listed · Needs access" with an explanatory note and cannot be selected.
 */
export default function ChooseStep({
  benchmarks,
  isLoading,
  error,
  onRetry,
  selectedId,
  onSelect,
}) {
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedCategory, setSelectedCategory] = useState("all");
  const searchInputRef = useRef(null);

  const normalizedQuery = searchQuery.trim().toLowerCase();

  const searchMatchedBenchmarks = useMemo(() => {
    if (!normalizedQuery) return benchmarks;
    return benchmarks.filter((entry) => {
      const entryCategory = inferBenchmarkCategory(entry);
      const resolvedGrader = graderLabelOf(entry.graderKind, entry.graderLabel);
      const searchable = [
        entry.name,
        entry.id,
        entry.domain,
        entry.family,
        categoryLabelOf(entryCategory),
        entry.description,
        resolvedGrader,
        entry.graderLabel,
        entry.graderKind,
        entry.upstream,
        entry.license,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return searchable.includes(normalizedQuery);
    });
  }, [benchmarks, normalizedQuery]);

  const categoryCounts = useMemo(() => {
    const counts = { all: searchMatchedBenchmarks.length };
    searchMatchedBenchmarks.forEach((entry) => {
      const category = inferBenchmarkCategory(entry);
      if (category) {
        counts[category] = (counts[category] || 0) + 1;
      }
    });
    return counts;
  }, [searchMatchedBenchmarks]);

  const activeCategory =
    selectedCategory === "all" ||
    normalizedQuery.length > 0 ||
    (categoryCounts[selectedCategory] || 0) > 0
      ? selectedCategory
      : "all";

  const visibleCategories = useMemo(
    () =>
      BENCHMARK_CATEGORIES.filter(
        (cat) =>
          cat.id === "all" ||
          cat.id === activeCategory ||
          (categoryCounts[cat.id] || 0) > 0,
      ),
    [categoryCounts, activeCategory],
  );

  const filteredBenchmarks = useMemo(() => {
    if (activeCategory === "all") return searchMatchedBenchmarks;
    return searchMatchedBenchmarks.filter(
      (entry) => inferBenchmarkCategory(entry) === activeCategory,
    );
  }, [searchMatchedBenchmarks, activeCategory]);

  const selectedEntry = useMemo(
    () =>
      selectedId
        ? benchmarks.find(
            (entry) =>
              entry.id === selectedId &&
              entry.accessStatus !== "needs_access" &&
              entry.accessStatus !== "coming_soon",
          ) || null
        : null,
    [benchmarks, selectedId],
  );

  const selectedHiddenByFilter = Boolean(
    selectedEntry &&
      !filteredBenchmarks.some((entry) => entry.id === selectedEntry.id),
  );

  if (isLoading) {
    return (
      <Stack alignItems="center" justifyContent="center" sx={{ py: 6 }}>
        <CircularProgress size={24} aria-label="Loading public benchmarks" />
      </Stack>
    );
  }

  if (error) {
    return (
      <Alert
        severity="error"
        variant="outlined"
        action={
          onRetry ? (
            <Button variant="outlined" size="small" color="inherit" onClick={onRetry}>
              Retry
            </Button>
          ) : null
        }
      >
        {errorMessage(error)}
      </Alert>
    );
  }

  if (!benchmarks.length) {
    return (
      <Box
        sx={{
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "8px",
          p: 3,
          textAlign: "center",
        }}
      >
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          No public benchmarks are available to import yet.
        </Typography>
      </Box>
    );
  }

  return (
    <Stack spacing={1.5}>
      {/* The intro stays with the search and chips, so the list never
          scrolls away from what it is for. */}
      <Stack
        spacing={1}
        sx={{
          position: "sticky",
          // Stick over the drawer body's 16px top padding too, so no card
          // shows above the header; the margin keeps its resting place.
          top: (theme) => theme.spacing(-2),
          mt: -2,
          zIndex: 1,
          bgcolor: "background.paper",
          pt: 2.5,
          pb: 1,
        }}
      >
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Pick a benchmark to import with its own grader and pinned upstream
          revision.
        </Typography>
        <TextField
          size="small"
          fullWidth
          inputRef={searchInputRef}
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape" && searchQuery) {
              event.stopPropagation();
              setSearchQuery("");
            }
          }}
          placeholder="Search benchmarks…"
          inputProps={{ "aria-label": "Search benchmarks" }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifer-linear"
                  width={14}
                  sx={{ color: "text.tertiary" }}
                />
              </InputAdornment>
            ),
            endAdornment: searchQuery ? (
              <InputAdornment position="end">
                <IconButton
                  size="small"
                  edge="end"
                  aria-label="Clear search"
                  onClick={() => {
                    setSearchQuery("");
                    searchInputRef.current?.focus();
                  }}
                >
                  <Iconify icon="solar:close-circle-linear" width={14} />
                </IconButton>
              </InputAdornment>
            ) : null,
          }}
        />

        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          role="group"
          aria-label="Filter benchmarks by category"
        >
          {visibleCategories.map((cat) => {
            const active = activeCategory === cat.id;
            const count = categoryCounts[cat.id] || 0;
            return (
              <Chip
                key={cat.id}
                clickable
                size="small"
                label={`${cat.label} (${count})`}
                color={active ? "primary" : "default"}
                variant={active ? "filled" : "outlined"}
                aria-pressed={active}
                onClick={() => setSelectedCategory(cat.id)}
              />
            );
          })}
        </Stack>
      </Stack>

      <Box role="status" aria-live="polite" sx={visuallyHidden}>
        {selectedHiddenByFilter
          ? `${filteredBenchmarks.length} ${
              filteredBenchmarks.length === 1 ? "benchmark" : "benchmarks"
            } matched · 1 selected shown`
          : `${filteredBenchmarks.length} ${
              filteredBenchmarks.length === 1 ? "benchmark" : "benchmarks"
            } shown`}
      </Box>

      {(filteredBenchmarks.length > 0 || selectedHiddenByFilter) && (
        <RadioGroup
          aria-label="Choose a public benchmark"
          value={selectedId || ""}
          onChange={(_, value) => {
            const picked = benchmarks.find((entry) => entry.id === value);
            if (
              picked &&
              picked.accessStatus !== "needs_access" &&
              picked.accessStatus !== "coming_soon"
            ) {
              onSelect(picked);
            }
          }}
        >
          <Stack spacing={1.5}>
            {selectedHiddenByFilter && (
              <BenchmarkChoiceCard
                entry={selectedEntry}
                selected
                hiddenByFilter
              />
            )}
            {filteredBenchmarks.map((entry) => {
              const unavailable =
                entry.accessStatus === "needs_access" ||
                entry.accessStatus === "coming_soon";
              const selected = !unavailable && entry.id === selectedId;
              return (
                <BenchmarkChoiceCard
                  key={entry.id}
                  entry={entry}
                  selected={selected}
                />
              );
            })}
          </Stack>
        </RadioGroup>
      )}

      {filteredBenchmarks.length === 0 && (
        <Box
          sx={{
            border: "1px dashed",
            borderColor: "divider",
            borderRadius: "8px",
            p: 3,
            textAlign: "center",
          }}
        >
          <Stack spacing={1.25} alignItems="center">
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {BENCHMARK_COPY.emptyFilterNotice}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={() => {
                setSearchQuery("");
                setSelectedCategory("all");
                searchInputRef.current?.focus();
              }}
            >
              Clear filters
            </Button>
          </Stack>
        </Box>
      )}
    </Stack>
  );
}

ChooseStep.propTypes = {
  benchmarks: PropTypes.arrayOf(PropTypes.object).isRequired,
  isLoading: PropTypes.bool,
  error: PropTypes.any,
  onRetry: PropTypes.func,
  selectedId: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
};
