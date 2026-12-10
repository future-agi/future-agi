import { useEffect, useId, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import When from "../components/When";
import { httpStatus } from "../utils/conclusions";
import { useSkillsAccess } from "../utils/access";
import {
  Avatar,
  Box,
  Button,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useSkillsList } from "src/api/skills";
import { useLibraryRuntime } from "src/api/skills/runtime";
import { paths } from "src/routes/paths";
import PageHeader from "src/components/page-header";
import StatusBadge from "src/components/status-badge";
import ListToolbar from "src/components/list-toolbar";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DataTable, DataTablePagination } from "src/components/data-table";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { FilterButton } from "src/components/filter";
import Iconify from "src/components/iconify";
import FilterChips from "src/sections/projects/LLMTracing/FilterChips";
import { useDebounce } from "src/hooks/use-debounce";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { typography } from "src/theme/typography";
import { usePreviewState } from "src/sections/skills/components/SkillsStatePreview";
import { FRONTMATTER_KEY_PATTERN, LIMITS } from "src/sections/skills/constants";
import NewSkillDialog from "./NewSkillDialog";
import ImportSkillsDialog from "./ImportSkillsDialog";
import LibraryEmptyState from "./LibraryEmptyState";
import AgentPicker from "./AgentPicker";
import {
  CHIP_VALUE_LABELS,
  CUSTOM_SHOW,
  agentLabel,
  chipRemovalParams,
  clearedFilterParams,
  contentSearchEnabled,
  filterChips,
  filterFields,
  filterRequest,
  filtersToRows,
  hasFilters,
  noResultsCopy,
  presetParams,
  readFilters,
  rowsToParams,
  showPresets,
  showValue,
  termSize,
  validContentSearch,
} from "./libraryFilters";
import SkillRowMenu from "./SkillRowMenu";
import { LibraryLoadsCell } from "../runtime/LinkedLoadsCell";
import { LOADED_7_DAYS } from "../runtime/runtimeCopy";
import { useSkillTracesEnabled } from "../runtime/skillTracesFlag";

// The list serializer's `runtime` field (SKILL-TRACES §6.6 Library): `loaded_7d` and the
// latest production move. The cell reads either casing; without the field it shows "—".
const libraryRuntime = (skill) => skill.runtime ?? null;
// Mirrors the server's search tokens, frontmatter.<key>:<value>, so too many can be named on the search field.
const FRONTMATTER_TERM = new RegExp(
  `(?<!\\S)frontmatter\\.([A-Za-z0-9_.-]{1,${LIMITS.MAX_FRONTMATTER_KEY}}):(\\S{1,${LIMITS.MAX_FRONTMATTER_VALUE}})(?!\\S)`,
  "g",
);
const countFrontmatterTerms = (search) =>
  [...search.matchAll(FRONTMATTER_TERM)].filter(([, key]) =>
    FRONTMATTER_KEY_PATTERN.test(key),
  ).length;

// Typing applies after the same pause as the product's other list searches.
const SEARCH_DELAY_MS = 500;
// The table box is this many rows tall while DataTable shows its first-load
// skeleton.
const FIRST_LOAD_ROWS = 8;
// Header sorting: the column a `sort` value marks, and back again. Only Name
// and Updated sort; `created` still works from a link but marks no header.
const COLUMN_FOR_SORT = new Map([
  ["name", "name"],
  ["updated", "updatedAt"],
]);
const SORT_FOR_COLUMN = new Map(
  [...COLUMN_FOR_SORT].map(([sort, column]) => [column, sort]),
);
// Show and Used by share a width; below sm they split their row.
const TOOLBAR_SELECT_SX = {
  width: { sm: 200 },
  flex: { xs: 1, sm: "none" },
  minWidth: 0,
};
// The offer under the box reads as a quiet s3 line until hovered.
const FILE_SEARCH_OFFER_SX = {
  typography: "s3",
  color: "text.secondary",
  minWidth: 0,
  maxWidth: 1,
  px: 0.5,
  justifyContent: "flex-start",
  textAlign: "left",
  overflowWrap: "anywhere",
  "&:hover": { color: "text.primary" },
};

// A file-text match takes up to this many s3 lines under the description, and
// table rows grow to fit them whenever the page has a match.
const MATCH_LINES = 2;
const MATCH_ROW_HEIGHT =
  ROW_HEIGHT.twoLine + MATCH_LINES * parseInt(typography.s3.lineHeight, 10);
const CLAMPED_MATCH_SX = {
  display: "-webkit-box",
  WebkitBoxOrient: "vertical",
  WebkitLineClamp: MATCH_LINES,
  overflow: "hidden",
  overflowWrap: "anywhere",
};
const NOT_IN_PRODUCTION_NOTE = " · latest, not in production yet";

// The first file-text match as one plain line: the file, the version it was
// found in and the server's masked snippet. File search reads each skill's
// latest version, so a match from a version production doesn't serve says so.
function matchLine(skill) {
  const [match] = skill.contentMatches ?? [];
  if (!match) return "";
  const live = skill.labels?.find((item) => item.name === "production");
  const note = live?.version === match.version ? "" : NOT_IN_PRODUCTION_NOTE;
  return `${match.path} (v${match.version}${note}): ${match.snippet}`;
}

// Text only, never markup. ph-no-capture keeps file contents out of PostHog
// autocapture and session replay. The table clamps it; the phone card wraps.
function ContentMatch({ skill, wrap = false }) {
  const line = matchLine(skill);
  if (!line) return null;
  return (
    <Typography
      className="ph-no-capture"
      variant="s3"
      sx={wrap ? { gridColumn: 1, overflowWrap: "anywhere" } : CLAMPED_MATCH_SX}
    >
      {line}
    </Typography>
  );
}
ContentMatch.propTypes = {
  skill: PropTypes.object.isRequired,
  wrap: PropTypes.bool,
};

// The list answer counts the skills whose files file-text search left out,
// whatever the reason; the notice gives that count and nothing more.
function skippedFilesCopy(count) {
  const skills = count === 1 ? "1 skill" : `${count} skills`;
  return `Files in ${skills} weren't searched.`;
}

// Error codes for a request the API refuses as too broad. Sending it again
// would fail the same way, so these ask for a narrower list instead of Retry.
const NARROW_TO_CHECK = {
  title: "Too many skills to check at once.",
  detail: "Pick an agent or add a filter, then try again.",
};
const TOO_BROAD = new Map([
  [
    "content_search_too_large",
    {
      title: "Too many skills to search inside files.",
      detail: "Pick an agent or add a filter, then search again.",
    },
  ],
  ["runtime_read_too_large", NARROW_TO_CHECK],
  ["runtime_read_budget_exceeded", NARROW_TO_CHECK],
]);
const LOAD_FAILED = {
  title: "Couldn't load skills.",
  detail: "Your library is still saved. Try loading it again.",
  retry: true,
};
const describeFailure = (code) => TOO_BROAD.get(code) ?? LOAD_FAILED;

// Below sm each skill is a stacked card: name and menu, description, then one quiet facts line.
function SkillCard({ skill, onOpen, traces = false }) {
  const production = skill.labels.find((item) => item.name === "production");
  return (
    <Box
      component="li"
      onClick={() => onOpen(skill)}
      sx={{
        display: "grid",
        gridTemplateColumns: "minmax(0, 1fr) auto",
        columnGap: 1,
        py: 1.5,
        borderBottom: 1,
        borderColor: "divider",
        cursor: "pointer",
      }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ minWidth: 0 }}
      >
        <Link
          component={RouterLink}
          to={paths.dashboard.skills.detail(skill.id)}
          state={{ skillName: skill.name }}
          underline="hover"
          color="text.primary"
          onClick={(event) => event.stopPropagation()}
          sx={{ typography: "s1", fontWeight: 500, overflowWrap: "anywhere" }}
        >
          {skill.name}
        </Link>
        {skill.hasDraft && <StatusBadge status="draft" label="Draft" />}
      </Stack>
      <Box
        sx={{
          gridColumn: 2,
          gridRow: "1 / span 2",
          alignSelf: "start",
          mr: -1,
        }}
      >
        <SkillRowMenu skill={skill} />
      </Box>
      <Typography
        variant="s3"
        color="text.secondary"
        sx={{ gridColumn: 1, overflowWrap: "anywhere" }}
      >
        {skill.description}
      </Typography>
      <ContentMatch skill={skill} wrap />
      <Typography
        variant="s3"
        color="text.secondary"
        sx={{ gridColumn: "1 / -1", mt: 0.5 }}
      >
        {production ? `Production v${production.version}` : "Not in production"}{" "}
        ·{" "}
        {skill.latestVersion
          ? `Latest v${skill.latestVersion}`
          : "Not published"}{" "}
        · {skill.usedBy === 1 ? "1 agent" : `${skill.usedBy ?? 0} agents`} ·{" "}
        <When value={skill.updatedAt} />
      </Typography>
      {/* §7.7: at 390 the "Loaded (7 days)" column moves into the stacked row. */}
      {traces && (
        <Stack
          component="span"
          direction="row"
          spacing={0.75}
          alignItems="baseline"
          data-library-loads="true"
          sx={{
            gridColumn: "1 / -1",
            mt: 0.25,
            typography: "s3",
            color: "text.secondary",
          }}
        >
          <span>{LOADED_7_DAYS}</span>
          <LibraryLoadsCell
            runtime={libraryRuntime(skill)}
            loading={skill.runtimeLoading}
            error={skill.runtimeError}
          />
        </Stack>
      )}
    </Box>
  );
}
SkillCard.propTypes = {
  skill: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
  traces: PropTypes.bool,
};

// The library remounts under a new key whenever the organization, workspace
// or user changes. What it holds only in memory (the search text, the file
// phrase, the agent's name, an open dialog) therefore never follows anyone
// into another scope.
export default function SkillsLibraryView() {
  const access = useSkillsAccess();
  return <ScopedLibrary key={access.scopeKey} canWrite={access.canWrite} />;
}

function ScopedLibrary({ canWrite = false }) {
  const navigate = useNavigate();
  const phone = useMediaQuery((theme) => theme.breakpoints.down("sm"));
  const traces = useSkillTracesEnabled();
  const [params, setParams] = useSearchParams();
  const [newTemplate, setNewTemplate] = useState(null);
  const searchHintId = useId();
  const searchRef = useRef(null);
  const agentRef = useRef(null);
  const location = useLocation();
  // Returning from draft preservation reopens the same retained migration review.
  const [reopenPlanIds] = useState(() => {
    const ids = location.state?.reopenMigration?.planIds;
    return Array.isArray(ids) &&
      ids.length &&
      ids.every((id) => typeof id === "string")
      ? ids
      : null;
  });
  const [importOpen, setImportOpen] = useState(Boolean(reopenPlanIds));
  useEffect(() => {
    if (location.state?.reopenMigration)
      navigate(`${location.pathname}${location.search}`, {
        replace: true,
        state: null,
      });
  }, [location, navigate]);

  // Writes one user action to the URL in a single update. The router does not
  // queue functional updates, so a second call in the same event would lose
  // the first call's changes.
  const changeParams = (changes, resetPage = true) => {
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        if (resetPage) next.delete("page");
        Object.entries(changes).forEach(([key, value]) => {
          if (value === "" || value == null) next.delete(key);
          else next.set(key, String(value));
        });
        return next;
      },
      { replace: true },
    );
  };

  // Filters, sort and paging are kept in the URL, and every control that shows
  // them reads them back from it: the request, Show, the agent picker, the
  // panel rows and the chips can never disagree. Text typed into the search
  // box never goes in it.
  const paramsKey = params.toString();
  const filters = useMemo(
    () => readFilters(new URLSearchParams(paramsKey), { traces }),
    [paramsKey, traces],
  );
  const sort = ["updated", "name", "created"].includes(params.get("sort"))
    ? params.get("sort")
    : "updated";
  const order = params.get("order") === "asc" ? "asc" : "desc";
  // Set only by an explicit `sort`; the default order marks no header.
  const sortedColumn = COLUMN_FOR_SORT.get(params.get("sort"));
  const parsedPage = Number(params.get("page") || 1);
  const page =
    Number.isSafeInteger(parsedPage) && parsedPage > 0 ? parsedPage : 1;
  const requestedPageSize = Number(
    params.get("page_size") || LIMITS.DEFAULT_PAGE_SIZE,
  );
  const pageSize = [10, 25, 50, 100].includes(requestedPageSize)
    ? requestedPageSize
    : LIMITS.DEFAULT_PAGE_SIZE;

  // The file-text phrase once it has been submitted. It stays in memory and is
  // never written to the URL.
  const [filePhrase, setFilePhrase] = useState("");
  // The agent picked in the picker, or a linked agent once the picker has
  // found its name. The agent chip takes its name from here.
  const [chosenAgent, setChosenAgent] = useState(null);
  const [filterOpen, setFilterOpen] = useState(false);

  // The box shows exactly what was typed, and `search` is the trimmed text it
  // last applied after a pause. Like the file phrase, and like the search
  // boxes on the other lists, both live in memory only and travel in the
  // request body, never in the URL. An old link's ?search= fills the box once
  // and is then removed from the address.
  const [term, setTerm] = useState(() => params.get("search") || "");
  const [search, setSearch] = useState(() => term.trim());
  const [phraseInvalid, setPhraseInvalid] = useState(false);
  const debouncedTerm = useDebounce(term.trim(), SEARCH_DELAY_MS);
  useEffect(() => {
    if (params.has("search")) changeParams({ search: null }, false);
    // Once, on mount; changeParams is rebuilt every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  // The paused text becomes the name search, from the first page.
  useEffect(() => {
    if (debouncedTerm === search) return;
    setSearch(debouncedTerm);
    if (params.has("page")) changeParams({ page: null });
    // Only a new paused value may apply; changeParams is rebuilt every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debouncedTerm]);

  const fileSearch = contentSearchEnabled();
  const typed = termSize(term);
  // Files are searched on request only, never while typing. The text leaves
  // the box for the in-memory phrase, and the name search it was is dropped,
  // since the two would narrow each other.
  const searchInsideFiles = () => {
    const valid = validContentSearch(term);
    setPhraseInvalid(!valid);
    if (!valid) return;
    setFilePhrase(term.trim());
    setTerm("");
    setSearch("");
    changeParams({ page: null });
  };
  // Enter submits the text as a file phrase while file search is on.
  const submitOnEnter = (event) => {
    if (event.key !== "Enter" || !fileSearch || !term.trim()) return;
    event.preventDefault();
    searchInsideFiles();
  };

  const query = useSkillsList({
    search,
    sort,
    order,
    page,
    pageSize,
    ...filterRequest(filters, filePhrase),
  });
  const statePreview = usePreviewState();
  const previewState =
    params.get("state") === "filtered-empty" ? "filtered-empty" : statePreview;
  const loading =
    previewState === "loading" || (!previewState && query.isPending);
  const status = httpStatus(query.error);
  const errorData =
    query.error?.response?.data ?? query.error?.data ?? query.error;
  const pageError =
    errorData?.page ??
    errorData?.errors?.page ??
    errorData?.detail?.page ??
    errorData?.details?.page;
  // While an earlier answer stands in for this one (placeholder data), its
  // rows say nothing about this page, so only a real answer is out of range.
  const answered = !query.isError && !query.isPlaceholderData;
  const outOfRange =
    !previewState &&
    page > 1 &&
    (status === 404 ||
      ([400, 422].includes(status) && Boolean(pageError)) ||
      (answered && query.data?.count > 0 && !query.data.results?.length));
  // The server rejects more frontmatter search terms than it allows; retrying the same search cannot help.
  const tooManyTerms =
    countFrontmatterTerms(search) > LIMITS.MAX_FRONTMATTER_TERMS;
  const searchRejected =
    !previewState &&
    tooManyTerms &&
    status === 400 &&
    errorData?.code === "invalid_selector";
  const failed =
    !outOfRange &&
    !searchRejected &&
    (previewState === "error" || (!previewState && query.isError));
  const failure = describeFailure(!previewState && errorData?.code);
  // No server rows show while loading or under an empty-state preview.
  const catalogueRows =
    loading || ["empty", "filtered-empty"].includes(previewState)
      ? []
      : query.data?.results || [];
  const runtimeQuery = useLibraryRuntime({
    skillIds: catalogueRows.map((skill) => skill.id),
    enabled: traces && !previewState,
  });
  const runtimeById = Object.fromEntries(
    (runtimeQuery.data?.rows || []).map((row) => [row.skillId, row.runtime]),
  );
  const rows = catalogueRows.map((skill) => ({
    ...skill,
    runtime: runtimeById[skill.id] ?? skill.runtime,
    runtimeLoading:
      runtimeQuery.isPending && runtimeQuery.fetchStatus !== "idle",
    runtimeError: runtimeQuery.isError,
  }));
  const count = ["empty", "filtered-empty"].includes(previewState)
    ? 0
    : query.data?.count || 0;
  const stats = previewState === "empty" ? { total: 0 } : query.data?.stats;
  // Skills whose files the file-text search skipped; a preview has none.
  const skippedFiles =
    (!previewState && query.data?.contentSearchWithheld) || 0;
  // A refetch only dims the rows on screen: one loader per wait.
  const refreshing = !previewState && !loading && query.isFetching;
  // An empty earlier answer standing in for the next one says nothing about
  // it, so the table keeps its skeleton instead of an empty state whose copy
  // would already describe the new search and filters.
  const waiting =
    loading ||
    (!previewState && query.isPlaceholderData && catalogueRows.length === 0);
  const tableRowHeight = rows.some((skill) => skill.contentMatches?.length)
    ? MATCH_ROW_HEIGHT
    : ROW_HEIGHT.twoLine;
  const filtered =
    previewState === "filtered-empty" ||
    Boolean(search || filePhrase) ||
    hasFilters(filters);
  const firstRun = !loading && !failed && stats?.total === 0 && !filtered;

  const presets = showPresets(traces);
  const show = showValue(filters, { traces });
  const showLabels = new Map(
    [...presets, CUSTOM_SHOW].map((item) => [item.value, item.label]),
  );
  // The panel offers the URL's own frontmatter key and label even when they
  // are not built in, so a shared link always has a row to show them.
  const urlKey = filters.frontmatter?.key ?? "";
  const urlLabel = filters.label;
  const fields = useMemo(
    () => filterFields({ traces, frontmatterKey: urlKey, label: urlLabel }),
    [traces, urlKey, urlLabel],
  );
  const panelRows = useMemo(() => filtersToRows(filters), [filters]);
  // The chosen agent's name, for as long as the URL still names that agent.
  const agentName =
    chosenAgent && chosenAgent.id === filters.agentId ? chosenAgent.name : "";
  const chips = useMemo(
    () => filterChips(filters, { content: filePhrase }),
    [filters, filePhrase],
  );
  const chipLabels = useMemo(() => {
    if (!filters.agentId) return CHIP_VALUE_LABELS;
    const agentChip = agentLabel(filters.agentId, agentName);
    return {
      ...CHIP_VALUE_LABELS,
      used_by_agent_id: { [filters.agentId]: agentChip },
    };
  }, [filters.agentId, agentName]);
  // With no `sort` in the URL no header is marked, though the list is newest
  // update first; a first click on Updated can then still ask for oldest.
  const sorting = useMemo(
    () => (sortedColumn ? [{ id: sortedColumn, desc: order === "desc" }] : []),
    [sortedColumn, order],
  );
  const empty = noResultsCopy({
    search,
    filters,
    content: filePhrase,
    show,
    agentName,
  });

  // The phrase and the agent's name live in memory beside the URL params.
  const forgetHeldFilters = () => {
    setFilePhrase("");
    setChosenAgent(null);
  };
  // The empty state's Clear filters empties everything: the box, the name
  // search, the filters, the phrase, the agent and any state preview.
  const clearSearchAndFilters = () => {
    forgetHeldFilters();
    setTerm("");
    setSearch("");
    setPhraseInvalid(false);
    changeParams({ ...clearedFilterParams(), state: null });
  };
  // The chips row's Clear removes every filter, the phrase and the agent, and
  // leaves the text in the box alone.
  const clearChips = () => {
    forgetHeldFilters();
    changeParams(clearedFilterParams());
  };
  // Removing any chip starts again from page 1.
  const removeChip = (index) => {
    const key = chips[index]?.key;
    if (!key) return;
    if (key === "content") setFilePhrase("");
    else if (key === "agent") setChosenAgent(null);
    changeParams(chipRemovalParams(key));
  };
  // A chip leads back to what set it: the box for the phrase, the picker for
  // the agent, and the Filter panel for everything else.
  const clickChip = (index) => {
    switch (chips[index]?.key) {
      case "content":
        searchRef.current?.focus();
        break;
      case "agent":
        agentRef.current?.focus();
        break;
      default:
        setFilterOpen(true);
    }
  };
  // Show writes its entry's params; "Custom" only names a mix no entry has.
  const pickShow = (value) => {
    if (value !== CUSTOM_SHOW.value) changeParams(presetParams(value));
  };
  const pickAgent = (agent) => {
    setChosenAgent(agent);
    changeParams({ used_by_agent_id: agent ? agent.id : null });
  };
  const changeSorting = ([first]) => {
    if (!first) {
      changeParams({ sort: null, order: null });
      return;
    }
    changeParams({
      sort: SORT_FOR_COLUMN.get(first.id) ?? "updated",
      order: first.desc ? "desc" : "asc",
    });
  };
  const retryLoad = () => {
    changeParams({ state: null }, false);
    query.refetch();
  };
  // The name travels with the link so the detail page can keep its breadcrumb if it can't load.
  const openSkill = (skill) =>
    navigate(paths.dashboard.skills.detail(skill.id), {
      state: { skillName: skill.name },
    });

  // At most one line sits under the box, the most pressing first.
  let searchHint = null;
  if (tooManyTerms) {
    searchHint = (
      <Typography variant="s3" color="error.main">
        {`Use up to ${LIMITS.MAX_FRONTMATTER_TERMS} frontmatter terms.`}
      </Typography>
    );
  } else if (phraseInvalid) {
    searchHint = (
      <Typography variant="s3" color="error.main">
        {`Enter ${LIMITS.MIN_CONTENT_QUERY}–${LIMITS.MAX_CONTENT_QUERY} characters without control characters.`}
      </Typography>
    );
  } else if (fileSearch && typed >= LIMITS.MIN_CONTENT_QUERY) {
    // The offer repeats the phrase; ph-no-capture keeps it out of PostHog
    // autocapture and replay.
    searchHint = (
      <Button
        size="small"
        color="inherit"
        className="ph-no-capture"
        startIcon={<Iconify icon="solar:magnifer-linear" width={14} />}
        onClick={searchInsideFiles}
        sx={FILE_SEARCH_OFFER_SX}
      >
        {`Search inside files for "${term.trim()}"`}
      </Button>
    );
  } else if (fileSearch && typed > 0) {
    searchHint = (
      <Typography variant="s3" color="text.secondary">
        {`Type ${LIMITS.MIN_CONTENT_QUERY} or more characters to search inside files too.`}
      </Typography>
    );
  }

  const columns = [
    {
      accessorKey: "name",
      header: "Name",
      minSize: 240,
      meta: { flex: 2 },
      enableSorting: true,
      cell: ({ row: { original: skill } }) => (
        <Stack sx={{ minWidth: 0 }}>
          <Stack direction="row" spacing={1} alignItems="center">
            <Link
              component={RouterLink}
              to={paths.dashboard.skills.detail(skill.id)}
              state={{ skillName: skill.name }}
              underline="hover"
              color="text.primary"
              onClick={(event) => event.stopPropagation()}
              sx={{ typography: "s1" }}
            >
              {skill.name}
            </Link>
            {skill.hasDraft && <StatusBadge status="draft" label="Draft" />}
          </Stack>
          <Typography variant="s3" color="text.secondary" noWrap>
            {skill.description}
          </Typography>
          <ContentMatch skill={skill} />
        </Stack>
      ),
    },
    {
      id: "production",
      header: "Production",
      size: 150,
      cell: ({ row: { original: skill } }) => {
        const production = skill.labels.find(
          (item) => item.name === "production",
        );
        return production ? (
          <StatusBadge status="released" label={`v${production.version}`} />
        ) : (
          <StatusBadge status="unset" label="Not in production" />
        );
      },
    },
    {
      accessorKey: "latestVersion",
      header: "Latest",
      size: 118,
      cell: ({ getValue }) => (getValue() ? `v${getValue()}` : "Not published"),
    },
    {
      accessorKey: "usedBy",
      header: "Used by",
      size: 118,
      cell: ({ getValue }) => {
        const used = Number(getValue() ?? 0);
        return used > 0 ? `${used} ${used === 1 ? "agent" : "agents"}` : "—";
      },
    },
    {
      accessorKey: "tags",
      header: "Tags",
      minSize: 150,
      meta: { flex: 1 },
      cell: ({ getValue }) => (
        <Typography variant="s3" noWrap>
          {getValue().join(", ") || "—"}
        </Typography>
      ),
    },
    // A server fetch, not a runtime load (UX-18); "Loaded (7 days)" is a separate column.
    { accessorKey: "fetches7d", header: "Fetched (7 days)", size: 135 },
    // Flagged (UX-01, UX-16, §15 D12): runtime loads beside fetches, with the short move state.
    ...(traces
      ? [
          {
            id: "loaded7d",
            header: LOADED_7_DAYS,
            minSize: 150,
            cell: ({ row: { original: skill } }) => (
              <LibraryLoadsCell
                runtime={libraryRuntime(skill)}
                loading={skill.runtimeLoading}
                error={skill.runtimeError}
              />
            ),
          },
        ]
      : []),
    {
      accessorKey: "updatedAt",
      header: "Updated",
      minSize: 170,
      enableSorting: true,
      cell: ({ row: { original: skill } }) => (
        <Stack direction="row" alignItems="center" spacing={1}>
          {skill.updatedBy && (
            <Avatar
              alt={skill.updatedBy.name}
              sx={{
                width: 20,
                height: 20,
                typography: "s3",
                fontFamily: "inherit",
              }}
            >
              {skill.updatedBy.name
                ?.split(/\s+/)
                .map((part) => part[0])
                .slice(0, 2)
                .join("")}
            </Avatar>
          )}
          <Stack>
            <Typography variant="s3">
              <When value={skill.updatedAt} />
            </Typography>
            <Typography variant="s3" color="text.secondary">
              {skill.updatedBy?.name || "API"}
            </Typography>
          </Stack>
        </Stack>
      ),
    },
    {
      id: "actions",
      header: "",
      size: 48,
      cell: ({ row: { original: skill } }) => <SkillRowMenu skill={skill} />,
    },
  ]
    .filter(
      (column) =>
        column.accessorKey !== "tags" ||
        rows.some((skill) => skill.tags?.length),
    )
    // Name and Updated sort on the server from their headers; nothing else sorts.
    .map((column) => ({ enableSorting: false, ...column }));

  return (
    <Stack spacing={1.5} sx={{ p: { xs: 2, md: 3 }, minWidth: 0 }}>
      <PageHeader
        title="Skills"
        description="Versioned instructions and files your agents load on demand."
        // Below sm the header stacks like Agent contexts: title, description, then one full-width row of buttons.
        sx={{
          mb: 0,
          flexDirection: { xs: "column", sm: "row" },
          gap: 1.5,
          "& > .MuiStack-root": { minWidth: 0, maxWidth: 1, ml: { xs: 0 } },
          "& > .MuiStack-root:last-of-type": {
            width: { xs: 1, sm: "auto" },
            "& > .MuiButton-root": { flex: { xs: 1, sm: "none" } },
          },
        }}
        actions={
          canWrite &&
          !firstRun && (
            <>
              <Button variant="outlined" onClick={() => setImportOpen(true)}>
                Import
              </Button>
              <Button
                variant="contained"
                color="primary"
                onClick={() => setNewTemplate("blank")}
              >
                New skill
              </Button>
            </>
          )
        }
      />
      {!loading && !failed && stats?.total > 0 && (
        <Typography variant="s3" color="text.secondary">
          {[
            `${stats.total} ${stats.total === 1 ? "skill" : "skills"}`,
            stats.inProduction > 0 && `${stats.inProduction} in production`,
            stats.fetches7d > 0 &&
              `${stats.fetches7d} ${stats.fetches7d === 1 ? "fetch" : "fetches"} in 7 days`,
            stats.myDrafts > 0 &&
              `${stats.myDrafts} ${stats.myDrafts === 1 ? "draft" : "drafts"}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      )}
      {!firstRun && (
        <Stack spacing={0.5} sx={{ minWidth: 0 }}>
          {/* One row: the box, then Show, Used by and Filter. Below sm the box
              wraps onto a row of its own and the other three share the next. */}
          <ListToolbar useFlexGap sx={{ flexWrap: "wrap", rowGap: 1 }}>
            {/* The box holds private text: a name search, or a file phrase before
                it is submitted. ph-no-capture keeps it out of PostHog autocapture
                and replay, with file search on or off. */}
            <FormSearchField
              className="ph-no-capture"
              inputRef={searchRef}
              searchQuery={term}
              placeholder="Search skills"
              autoComplete="off"
              error={tooManyTerms || phraseInvalid}
              inputProps={{
                "aria-label": "Search skills",
                "aria-describedby": searchHint ? searchHintId : undefined,
              }}
              onChange={(event) => {
                setPhraseInvalid(false);
                setTerm(event.target.value);
              }}
              onKeyDown={submitOnEnter}
              sx={{ width: { xs: 1, sm: 280 }, minWidth: 0 }}
            />
            <Stack
              direction="row"
              spacing={1}
              useFlexGap
              alignItems="center"
              sx={{ width: { xs: 1, sm: "auto" }, minWidth: 0 }}
            >
              <TextField
                select
                size="small"
                value={show}
                onChange={(event) => pickShow(event.target.value)}
                SelectProps={{
                  inputProps: { "aria-label": "Show" },
                  renderValue: (value) => showLabels.get(value) ?? "",
                }}
                sx={TOOLBAR_SELECT_SX}
              >
                {presets.map((preset) => (
                  <MenuItem key={preset.value} value={preset.value}>
                    {preset.hint ? (
                      <Stack sx={{ minWidth: 0 }}>
                        <span>{preset.label}</span>
                        <Typography variant="s3" color="text.secondary">
                          {preset.hint}
                        </Typography>
                      </Stack>
                    ) : (
                      preset.label
                    )}
                  </MenuItem>
                ))}
                {/* Listed only while the filters match no entry above. */}
                {show === CUSTOM_SHOW.value && (
                  <MenuItem value={CUSTOM_SHOW.value} disabled>
                    {CUSTOM_SHOW.label}
                  </MenuItem>
                )}
              </TextField>
              <AgentPicker
                agentId={filters.agentId}
                chosen={chosenAgent}
                inputRef={agentRef}
                onNameKnown={setChosenAgent}
                onChange={pickAgent}
                sx={TOOLBAR_SELECT_SX}
              />
              <FilterButton
                fields={fields}
                value={panelRows}
                onChange={(nextRows) =>
                  changeParams(rowsToParams(nextRows, { traces }))
                }
                open={filterOpen}
                onOpenChange={setFilterOpen}
                showAi={false}
              />
            </Stack>
          </ListToolbar>
          {searchHint && (
            <Box id={searchHintId} sx={{ display: "flex", minWidth: 0 }}>
              {searchHint}
            </Box>
          )}
        </Stack>
      )}
      {!firstRun && chips.length > 0 && (
        // Chips repeat the phrase and filter values: no PostHog autocapture
        // or replay of them.
        <Box className="ph-no-capture" sx={{ minWidth: 0 }}>
          <FilterChips
            extraFilters={chips}
            fieldLabelMap={chipLabels}
            onRemoveFilter={removeChip}
            onClearAll={clearChips}
            onAddFilter={() => setFilterOpen(true)}
            onChipClick={clickChip}
          />
        </Box>
      )}
      {/* Above the results, since it can be what explains an empty list. */}
      {!waiting && !failed && skippedFiles > 0 && (
        <Typography role="status" variant="s3" color="text.secondary">
          {skippedFilesCopy(skippedFiles)}
        </Typography>
      )}
      {outOfRange ? (
        <EmptyState
          variant="no-results"
          title="This page is no longer available"
          description="Your filters are kept."
          action={
            <Button
              variant="outlined"
              onClick={() => changeParams({ page: 1 }, false)}
            >
              Go to first page
            </Button>
          }
        />
      ) : failed ? (
        <ErrorState
          title={failure.title}
          detail={failure.detail}
          onRetry={failure.retry ? retryLoad : undefined}
        />
      ) : firstRun ? (
        <LibraryEmptyState
          isViewer={!canWrite}
          onCreate={setNewTemplate}
          onImport={() => setImportOpen(true)}
        />
      ) : !waiting && rows.length === 0 && count > 0 ? (
        <EmptyState
          variant="no-results"
          title="No skills on this page"
          description="The library changed since you opened this page."
          action={
            <Button
              variant="outlined"
              onClick={() => changeParams({ page: 1 }, false)}
            >
              Go to first page
            </Button>
          }
        />
      ) : !waiting && rows.length === 0 ? (
        <EmptyState
          variant="no-results"
          icon="solar:magnifer-linear"
          // The title can repeat the typed search, so it stays out of PostHog
          // autocapture and replay, with file search on or off.
          title={
            <Box component="span" className="ph-no-capture">
              {empty.title}
            </Box>
          }
          description={empty.lines.map((line) => (
            <Box key={line} component="span" sx={{ display: "block" }}>
              {line}
            </Box>
          ))}
          onClearFilters={clearSearchAndFilters}
        />
      ) : (
        <Box sx={{ minWidth: 0 }}>
          {phone && waiting && (
            <ContentSkeleton variant="rows" rows={6} label="Loading skills" />
          )}
          {phone && !waiting && (
            <Stack
              component="ul"
              aria-label="Skills"
              aria-busy={refreshing || undefined}
              sx={{
                listStyle: "none",
                m: 0,
                p: 0,
                opacity: refreshing ? 0.5 : 1,
              }}
            >
              {rows.map((skill) => (
                <SkillCard
                  key={skill.id}
                  skill={skill}
                  onOpen={openSkill}
                  traces={traces}
                />
              ))}
            </Stack>
          )}
          {!phone && (
            // First load: DataTable's skeleton rows under the real headers. A
            // refetch dims the rows already shown instead.
            <Box
              sx={{
                height:
                  (waiting ? FIRST_LOAD_ROWS : rows.length) * tableRowHeight +
                  TABLE_HEADER_HEIGHT.default,
                "& .MuiDataGrid-row:last-child .MuiDataGrid-cell": {
                  borderBottom: 0,
                },
              }}
            >
              <DataTable
                columns={columns}
                data={rows}
                rowCount={count}
                rowHeight={tableRowHeight}
                isLoading={waiting || refreshing}
                sorting={sorting}
                onSortingChange={changeSorting}
                onRowClick={openSkill}
              />
            </Box>
          )}
          {!waiting && (
            <Box
              sx={{
                "& > .MuiBox-root": {
                  flexWrap: "wrap",
                  columnGap: { xs: 1, sm: 2 },
                  px: { xs: 0, sm: 2 },
                },
              }}
            >
              <DataTablePagination
                page={page - 1}
                pageSize={pageSize}
                pageSizeOptions={[10, 25, 50, 100]}
                total={count}
                disabled={query.isFetching}
                onPageChange={(nextPage) =>
                  changeParams({ page: nextPage + 1 }, false)
                }
                onPageSizeChange={(size) => changeParams({ page_size: size })}
              />
            </Box>
          )}
        </Box>
      )}
      {canWrite && newTemplate !== null && (
        <NewSkillDialog
          open
          onClose={() => setNewTemplate(null)}
          initialTemplate={newTemplate}
        />
      )}
      {canWrite && importOpen && (
        <ImportSkillsDialog
          open
          onClose={() => setImportOpen(false)}
          {...(reopenPlanIds ? { initialTab: "migration", reopenPlanIds } : {})}
        />
      )}
    </Stack>
  );
}
ScopedLibrary.propTypes = {
  canWrite: PropTypes.bool,
};
