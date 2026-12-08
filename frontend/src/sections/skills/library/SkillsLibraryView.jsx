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
import {
  FRONTMATTER_KEY_PATTERN,
  LIMITS,
} from "src/sections/skills/constants";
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
// Mirrors the server's search tokens, frontmatter.<key>:<value>, so too many can be named under the search box.
const FRONTMATTER_TERM = new RegExp(
  `(?<!\\S)frontmatter\\.([A-Za-z0-9_.-]{1,${LIMITS.MAX_FRONTMATTER_KEY}}):(\\S{1,${LIMITS.MAX_FRONTMATTER_VALUE}})(?!\\S)`,
  "g",
);
const countFrontmatterTerms = (search) =>
  [...search.matchAll(FRONTMATTER_TERM)].filter(([, key]) =>
    FRONTMATTER_KEY_PATTERN.test(key),
  ).length;

// The search box waits for a pause in typing, like the other lists.
const SEARCH_DELAY_MS = 500;
// First load: DataTable's skeleton rows, in a box this many rows tall.
const SKELETON_ROWS = 8;
// The `sort` values a header shows, and the column that shows each.
const SORT_COLUMNS = { name: "name", updated: "updatedAt", created: null };

// A file-text match takes up to two s3 lines under the description in the table.
const MATCH_LINES = 2;
const MATCH_ROW_HEIGHT =
  ROW_HEIGHT.twoLine + MATCH_LINES * parseInt(typography.s3.lineHeight, 10);

// A file-text search row's match: the file, its version and the masked
// snippet, rendered as plain text. File search reads each skill's latest
// version, so a match from a version that is not in production says so.
// ph-no-capture keeps the file text out of PostHog autocapture and replay.
function ContentMatch({ skill, wrap = false }) {
  const match = skill.contentMatches?.[0];
  if (!match) return null;
  const production = skill.labels?.find((item) => item.name === "production");
  const note =
    production?.version === match.version
      ? ""
      : " · latest, not in production yet";
  return (
    <Typography
      className="ph-no-capture"
      variant="s3"
      sx={
        wrap
          ? { gridColumn: 1, overflowWrap: "anywhere" }
          : {
              display: "-webkit-box",
              WebkitBoxOrient: "vertical",
              WebkitLineClamp: MATCH_LINES,
              overflow: "hidden",
              overflowWrap: "anywhere",
            }
      }
    >
      {`${match.path} (v${match.version}${note}): ${match.snippet}`}
    </Typography>
  );
}
ContentMatch.propTypes = {
  skill: PropTypes.object.isRequired,
  wrap: PropTypes.bool,
};

// File-text search leaves out skills whose files it did not search, for any
// reason. The notice gives the count only, never a file or a reason.
const contentWithheldNotice = (count) =>
  count === 1
    ? "Files in 1 skill weren't searched."
    : `Files in ${count} skills weren't searched.`;

// The API's answers when a request would read more than it allows.
const FILE_SEARCH_TOO_BROAD = "content_search_too_large";
const RUNTIME_TOO_BROAD = [
  "runtime_read_too_large",
  "runtime_read_budget_exceeded",
];
const errorCopy = (code) => {
  if (code === FILE_SEARCH_TOO_BROAD)
    return {
      title: "Too many skills to search inside files.",
      detail: "Pick an agent or add a filter, then search again.",
    };
  if (RUNTIME_TOO_BROAD.includes(code))
    return {
      title: "Too many skills to check at once.",
      detail: "Pick an agent or add a filter, then try again.",
    };
  return {
    title: "Couldn't load skills.",
    detail: "Your library is still saved. Try loading it again.",
    retry: true,
  };
};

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

// Another workspace or user starts a fresh library: the search text and the
// file-text phrase, which live only in memory, the agent name and any open
// dialog never carry over.
export default function SkillsLibraryView() {
  const { canWrite, scopeKey } = useSkillsAccess();
  return <ScopedLibrary key={scopeKey} canWrite={canWrite} />;
}

function ScopedLibrary({ canWrite }) {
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

  // One URL change per user action: the router's functional update is not
  // queued, so two calls in one event would overwrite each other.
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

  // The URL is the source of truth for the filters, sort and paging: the
  // request, the Show select, the agent picker, the panel rows and the chips
  // are all read from it. Text typed into the search box never goes in it.
  const paramsKey = params.toString();
  const filters = useMemo(
    () => readFilters(new URLSearchParams(paramsKey), { traces }),
    [paramsKey, traces],
  );
  const sortParam = params.get("sort");
  const sort = ["updated", "name", "created"].includes(sortParam)
    ? sortParam
    : "updated";
  const order = params.get("order") === "asc" ? "asc" : "desc";
  const parsedPage = Number(params.get("page") || 1);
  const page =
    Number.isSafeInteger(parsedPage) && parsedPage > 0 ? parsedPage : 1;
  const requestedPageSize = Number(
    params.get("page_size") || LIMITS.DEFAULT_PAGE_SIZE,
  );
  const pageSize = [10, 25, 50, 100].includes(requestedPageSize)
    ? requestedPageSize
    : LIMITS.DEFAULT_PAGE_SIZE;
  // The submitted file-text phrase, held in memory only. Until it is
  // submitted, the typed text is a name search: after the pause it is sent
  // as `search`, like any other name search.
  const [content, setContent] = useState("");
  // The agent last picked, or named once suggestions found it, so its name
  // outlives the suggestions.
  const [chosenAgent, setChosenAgent] = useState(null);
  const [filterOpen, setFilterOpen] = useState(false);

  // The box's text and the name search it last applied. Like the file phrase,
  // and like the search boxes on the other lists, they live in memory only
  // and travel in the request body, never in the URL. An old link's ?search=
  // fills the box once and is then removed from the address.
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
    // Runs on the paused value only; changeParams is rebuilt every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debouncedTerm]);
  const fileSearch = contentSearchEnabled();
  const typed = termSize(term);
  // File text is searched on request only, never as you type: the term moves
  // into the in-memory phrase, and the name search it replaces is dropped,
  // since the two would narrow each other.
  const searchInsideFiles = () => {
    if (!validContentSearch(term)) {
      setPhraseInvalid(true);
      return;
    }
    setContent(term.trim());
    setPhraseInvalid(false);
    setTerm("");
    setSearch("");
    changeParams({ page: null });
  };

  const query = useSkillsList({
    search,
    sort,
    order,
    page,
    pageSize,
    ...filterRequest(filters, content),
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
  // Previous rows stand in while the next request loads, so an empty page
  // is judged only on the answer for this page.
  const outOfRange =
    !previewState &&
    page > 1 &&
    (status === 404 ||
      ([400, 422].includes(status) && Boolean(pageError)) ||
      (!query.isError &&
        !query.isPlaceholderData &&
        query.data?.count > 0 &&
        !query.data.results?.length));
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
  const failure = errorCopy(previewState ? undefined : errorData?.code);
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
  const contentWithheld = previewState
    ? 0
    : query.data?.contentSearchWithheld || 0;
  // One loader per wait: the rows already shown are dimmed, not replaced.
  const refreshing = !previewState && !loading && query.isFetching;
  // An empty previous answer standing in for the next one says nothing about
  // it, so the table waits on its skeleton instead of an empty state whose
  // copy already reads from the new search and filters.
  const waiting =
    loading ||
    (!previewState && query.isPlaceholderData && catalogueRows.length === 0);
  const rowHeight = rows.some((skill) => skill.contentMatches?.length)
    ? MATCH_ROW_HEIGHT
    : ROW_HEIGHT.twoLine;
  const filtered =
    previewState === "filtered-empty" ||
    Boolean(search || content) ||
    hasFilters(filters);
  const firstRun = !loading && !failed && stats?.total === 0 && !filtered;

  const presets = showPresets(traces);
  const show = showValue(filters, { traces });
  const showLabel = (value) =>
    [...presets, CUSTOM_SHOW].find((item) => item.value === value)?.label ??
    "";
  const frontmatterKey = filters.frontmatter?.key ?? "";
  const fields = useMemo(
    () => filterFields({ traces, frontmatterKey, label: filters.label }),
    [traces, frontmatterKey, filters.label],
  );
  const panelRows = useMemo(() => filtersToRows(filters), [filters]);
  const agentName =
    filters.agentId && chosenAgent?.id === filters.agentId
      ? chosenAgent.name
      : "";
  const chips = useMemo(
    () => filterChips(filters, { content }),
    [filters, content],
  );
  const chipLabels = useMemo(
    () => ({
      ...CHIP_VALUE_LABELS,
      ...(filters.agentId
        ? {
            used_by_agent_id: {
              [filters.agentId]: agentLabel(filters.agentId, agentName),
            },
          }
        : {}),
    }),
    [filters.agentId, agentName],
  );
  // Only an explicit sort shows on a header: the default (recently updated)
  // shows none, so a click on Updated can still reach oldest first.
  const sortColumn = sortParam === sort ? SORT_COLUMNS[sort] : undefined;
  const sorting = useMemo(
    () => (sortColumn ? [{ id: sortColumn, desc: order === "desc" }] : []),
    [sortColumn, order],
  );
  const empty = noResultsCopy({
    search,
    filters,
    content,
    show,
    agentName,
  });

  // The empty state's Clear filters: the box, every filter, the file phrase,
  // the agent and a state preview.
  const clearFilters = () => {
    setContent("");
    setChosenAgent(null);
    setPhraseInvalid(false);
    setTerm("");
    setSearch("");
    changeParams({ state: null, ...clearedFilterParams() });
  };
  // The chips row's Clear: every filter, the file phrase and the agent. The
  // search box keeps its text.
  const clearChips = () => {
    setContent("");
    setChosenAgent(null);
    changeParams(clearedFilterParams());
  };
  const removeChip = (index) => {
    const chip = chips[index];
    if (!chip) return;
    if (chip.key === "content") setContent("");
    if (chip.key === "agent") setChosenAgent(null);
    // A changed filter set starts from the first page.
    changeParams(chipRemovalParams(chip.key));
  };
  // A chip opens the panel at the Filter button; the agent and file chips go
  // to the control that set them.
  const clickChip = (index) => {
    const key = chips[index]?.key;
    if (key === "content") searchRef.current?.focus();
    else if (key === "agent") agentRef.current?.focus();
    else setFilterOpen(true);
  };
  const changeSorting = ([first]) =>
    changeParams(
      first
        ? {
            sort: first.id === SORT_COLUMNS.name ? "name" : "updated",
            order: first.desc ? "desc" : "asc",
          }
        : { sort: null, order: null },
    );
  // The name travels with the link so the detail page can keep its breadcrumb if it can't load.
  const openSkill = (skill) =>
    navigate(paths.dashboard.skills.detail(skill.id), {
      state: { skillName: skill.name },
    });

  const underBox = tooManyTerms ? (
    <Typography variant="s3" color="error.main">
      {`Use up to ${LIMITS.MAX_FRONTMATTER_TERMS} frontmatter terms.`}
    </Typography>
  ) : phraseInvalid ? (
    <Typography variant="s3" color="error.main">
      {`Enter ${LIMITS.MIN_CONTENT_QUERY}–${LIMITS.MAX_CONTENT_QUERY} characters without control characters.`}
    </Typography>
  ) : fileSearch && typed >= LIMITS.MIN_CONTENT_QUERY ? (
    // ph-no-capture keeps the phrase out of PostHog autocapture and replay.
    <Button
      size="small"
      color="inherit"
      className="ph-no-capture"
      startIcon={<Iconify icon="solar:magnifer-linear" width={14} />}
      onClick={searchInsideFiles}
      sx={{
        typography: "s3",
        color: "text.secondary",
        minWidth: 0,
        maxWidth: 1,
        px: 0.5,
        justifyContent: "flex-start",
        overflowWrap: "anywhere",
        textAlign: "left",
        "&:hover": { color: "text.primary" },
      }}
    >
      {`Search inside files for "${term.trim()}"`}
    </Button>
  ) : fileSearch && typed > 0 ? (
    <Typography variant="s3" color="text.secondary">
      {`Type ${LIMITS.MIN_CONTENT_QUERY} or more characters to search inside files too.`}
    </Typography>
  ) : null;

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
    // Only Name and Updated sort, on the server, from their headers.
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
          {/* Search, then Show, Used by and Filter. Below sm the box takes its own row. */}
          <ListToolbar useFlexGap sx={{ flexWrap: "wrap", rowGap: 1 }}>
            {/* With file search on, the box holds the file phrase before it is
                submitted; ph-no-capture keeps it out of PostHog autocapture and replay. */}
            <FormSearchField
              className={fileSearch ? "ph-no-capture" : undefined}
              inputRef={searchRef}
              searchQuery={term}
              placeholder="Search skills"
              autoComplete="off"
              error={tooManyTerms || phraseInvalid}
              inputProps={{
                "aria-label": "Search skills",
                "aria-describedby": underBox ? searchHintId : undefined,
              }}
              onChange={(event) => {
                setTerm(event.target.value);
                setPhraseInvalid(false);
              }}
              onKeyDown={(event) => {
                if (event.key !== "Enter" || !fileSearch || !term.trim())
                  return;
                event.preventDefault();
                searchInsideFiles();
              }}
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
                onChange={(event) => {
                  if (event.target.value !== CUSTOM_SHOW.value)
                    changeParams(presetParams(event.target.value));
                }}
                SelectProps={{
                  inputProps: { "aria-label": "Show" },
                  renderValue: showLabel,
                }}
                sx={{
                  width: { sm: 200 },
                  flex: { xs: 1, sm: "none" },
                  minWidth: 0,
                }}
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
                {/* Shown only while the filters match no option. */}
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
                onChange={(agent) => {
                  setChosenAgent(agent);
                  changeParams({ used_by_agent_id: agent?.id ?? null });
                }}
                sx={{
                  width: { sm: 200 },
                  flex: { xs: 1, sm: "none" },
                  minWidth: 0,
                }}
              />
              <FilterButton
                fields={fields}
                value={panelRows}
                onChange={(next) => changeParams(rowsToParams(next, { traces }))}
                open={filterOpen}
                onOpenChange={setFilterOpen}
                showAi={false}
              />
            </Stack>
          </ListToolbar>
          {underBox && (
            <Box id={searchHintId} sx={{ display: "flex", minWidth: 0 }}>
              {underBox}
            </Box>
          )}
        </Stack>
      )}
      {!firstRun && chips.length > 0 && (
        // ph-no-capture keeps the file phrase and filter values out of PostHog autocapture and replay.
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
      {/* Above the results, so it also explains a search with no matches. */}
      {!waiting && !failed && contentWithheld > 0 && (
        <Typography variant="s3" color="text.secondary" role="status">
          {contentWithheldNotice(contentWithheld)}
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
          onRetry={
            failure.retry
              ? () => {
                  changeParams({ state: null }, false);
                  query.refetch();
                }
              : undefined
          }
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
          // The title repeats the term, which may be a file phrase typed before it was submitted.
          title={
            fileSearch && search ? (
              <Box component="span" className="ph-no-capture">
                {empty.title}
              </Box>
            ) : (
              empty.title
            )
          }
          description={empty.lines.map((line) => (
            <Box key={line} component="span" sx={{ display: "block" }}>
              {line}
            </Box>
          ))}
          onClearFilters={clearFilters}
        />
      ) : (
        <Box sx={{ minWidth: 0 }}>
          {phone ? (
            waiting ? (
              <ContentSkeleton variant="rows" rows={6} label="Loading skills" />
            ) : (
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
            )
          ) : (
            <Box
              sx={{
                height:
                  (waiting ? SKELETON_ROWS : rows.length) * rowHeight +
                  TABLE_HEADER_HEIGHT.default,
                "& .MuiDataGrid-row:last-child .MuiDataGrid-cell": {
                  borderBottom: 0,
                },
              }}
            >
              {/* First load: skeleton rows under the real headers. A refetch dims the rows shown. */}
              <DataTable
                columns={columns}
                data={rows}
                rowCount={count}
                rowHeight={rowHeight}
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
ScopedLibrary.propTypes = { canWrite: PropTypes.bool };
