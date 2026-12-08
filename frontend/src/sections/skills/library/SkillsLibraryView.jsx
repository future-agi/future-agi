import { useEffect, useId, useState } from "react";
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
  Autocomplete,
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
import FilterTrigger from "src/components/filter/FilterTrigger";
import { dsSize } from "src/theme/ds-tokens";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { typography } from "src/theme/typography";
import { usePreviewState } from "src/sections/skills/components/SkillsStatePreview";
import {
  FRONTMATTER_KEY_PATTERN,
  FRONTMATTER_OPS,
  FRONTMATTER_PRESENCE_OPS,
  LIMITS,
  SYSTEM_LABELS,
} from "src/sections/skills/constants";
import NewSkillDialog from "./NewSkillDialog";
import ImportSkillsDialog from "./ImportSkillsDialog";
import LibraryEmptyState from "./LibraryEmptyState";
import LibraryEvidenceFilters from "./LibraryEvidenceFilters";
import { EVIDENCE_URL_PARAMS, evidenceParams } from "./libraryEvidence";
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

// A file-text match takes up to two s3 lines under the description in the table.
const MATCH_LINES = 2;
const MATCH_ROW_HEIGHT =
  ROW_HEIGHT.twoLine + MATCH_LINES * parseInt(typography.s3.lineHeight, 10);

// A file-text search row's match: the file, its version and the masked
// snippet, rendered as plain text. ph-no-capture keeps the file text out of
// PostHog autocapture and replay.
function ContentMatch({ skill, wrap = false }) {
  const match = skill.contentMatches?.[0];
  if (!match) return null;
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
      {`${match.path} (v${match.version}): ${match.snippet}`}
    </Typography>
  );
}
ContentMatch.propTypes = {
  skill: PropTypes.object.isRequired,
  wrap: PropTypes.bool,
};

// File-text search leaves out a skill whose files can't be searched safely.
// The notice gives the count only, never a file or a reason.
const contentWithheldNotice = (count) =>
  count === 1
    ? "1 skill could not be searched by file content."
    : `${count} skills could not be searched by file content.`;

// The API's answer when a search would read more than it allows.
const TOO_BROAD_CODES = [
  "content_search_too_large",
  "runtime_read_too_large",
  "runtime_read_budget_exceeded",
];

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

// Another workspace or user starts a fresh library: the file-text search, which
// lives only in memory, and any open dialog never carry over to the new scope.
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
  const frontmatterOpId = useId();
  const moreFiltersId = useId();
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
  const search = params.get("search") || "";
  const tag = params.get("tag") || "";
  const label = params.get("label") || "";
  const frontmatterKey = params.get("frontmatter_key") || "";
  const frontmatterOp = FRONTMATTER_OPS.some(
    (item) => item.value === params.get("frontmatter_op"),
  )
    ? params.get("frontmatter_op")
    : "equals";
  const frontmatterValue = params.get("frontmatter_value") || "";
  const presenceOp = FRONTMATTER_PRESENCE_OPS.includes(frontmatterOp);
  const frontmatterKeyInvalid =
    Boolean(frontmatterKey) &&
    (frontmatterKey.length > LIMITS.MAX_FRONTMATTER_KEY ||
      !FRONTMATTER_KEY_PATTERN.test(frontmatterKey));
  // Send only a filter the API accepts, so a half-typed key or value never returns a 400.
  const frontmatterComplete =
    Boolean(frontmatterKey) &&
    !frontmatterKeyInvalid &&
    (presenceOp ||
      (frontmatterValue.trim() !== "" &&
        frontmatterValue.length <= LIMITS.MAX_FRONTMATTER_VALUE));
  const frontmatter = frontmatterComplete
    ? {
        frontmatterKey,
        frontmatterOp,
        ...(presenceOp ? {} : { frontmatterValue }),
      }
    : {};
  const sort = ["updated", "name", "created"].includes(params.get("sort"))
    ? params.get("sort")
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
  // The applied file-text phrase. Kept out of the URL on purpose.
  const [content, setContent] = useState("");
  const evidence = evidenceParams(params, { traces, content });
  const evidenceCount = Object.keys(evidence).length;
  // A link that carries evidence filters opens with them showing.
  const [moreFiltersOpen, setMoreFiltersOpen] = useState(evidenceCount > 0);
  // The agent last picked in More filters, so its name survives closing the row.
  const [chosenAgent, setChosenAgent] = useState(null);
  const query = useSkillsList({
    ...evidence,
    search,
    tag,
    label,
    sort,
    order,
    page,
    pageSize,
    ...frontmatter,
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
  const outOfRange =
    !previewState &&
    page > 1 &&
    (status === 404 ||
      ([400, 422].includes(status) && Boolean(pageError)) ||
      (!query.isError && query.data?.count > 0 && !query.data.results?.length));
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
  const catalogueRows = ["empty", "filtered-empty"].includes(previewState)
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
  const tooBroad = failed && TOO_BROAD_CODES.includes(errorData?.code);
  const rowHeight = rows.some((skill) => skill.contentMatches?.length)
    ? MATCH_ROW_HEIGHT
    : ROW_HEIGHT.twoLine;
  const filtered =
    previewState === "filtered-empty" ||
    Boolean(search || tag || label || frontmatterKey) ||
    evidenceCount > 0;
  const firstRun = !loading && !failed && stats?.total === 0 && !filtered;
  // This page supplies suggestions, not an exhaustive workspace tag inventory.
  const tagSuggestions = [
    ...new Set([...(tag ? [tag] : []), ...rows.flatMap((skill) => skill.tags)]),
  ].sort();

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
  const clearFilters = () => {
    setContent("");
    setChosenAgent(null);
    setMoreFiltersOpen(false);
    changeParams({
      search: null,
      tag: null,
      label: null,
      frontmatter_key: null,
      frontmatter_op: null,
      frontmatter_value: null,
      state: null,
      ...Object.fromEntries(EVIDENCE_URL_PARAMS.map((key) => [key, null])),
    });
  };
  // The name travels with the link so the detail page can keep its breadcrumb if it can't load.
  const openSkill = (skill) =>
    navigate(paths.dashboard.skills.detail(skill.id), {
      state: { skillName: skill.name },
    });
  const columns = [
    {
      accessorKey: "name",
      header: "Name",
      minSize: 240,
      meta: { flex: 2 },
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
    .map((column) => ({ ...column, enableSorting: false }));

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
      {!loading && query.isFetching && query.data && (
        <StatusBadge status="checking" label="Updating…" />
      )}
      {!firstRun && (
        <ListToolbar
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "stretch", sm: "flex-end" }}
          useFlexGap
          sx={{
            flexWrap: "wrap",
            rowGap: 1,
            "& > *": { maxWidth: "100%", flexShrink: 0 },
          }}
        >
          <FormSearchField
            sx={{ width: { xs: 1, sm: 280 }, minWidth: 0 }}
            label="Search skills"
            searchQuery={search}
            placeholder="Search skills"
            inputProps={{ "aria-label": "Search skills" }}
            error={tooManyTerms}
            helperText={
              tooManyTerms
                ? `Use up to ${LIMITS.MAX_FRONTMATTER_TERMS} frontmatter terms.`
                : undefined
            }
            onChange={(event) => changeParams({ search: event.target.value })}
          />
          <Autocomplete
            freeSolo
            autoSelect
            selectOnFocus
            forcePopupIcon
            size="small"
            options={tagSuggestions}
            value={tag || null}
            onChange={(_event, value) =>
              changeParams({ tag: value?.trim() || "" })
            }
            sx={{
              width: { xs: 1, sm: 200 },
              "& .MuiOutlinedInput-root": { height: dsSize.control.sm, py: 0 },
            }}
            renderInput={(inputParams) => (
              <TextField
                {...inputParams}
                size="small"
                label="Tag"
                placeholder="Any tag"
              />
            )}
          />
          <TextField
            select
            label="Label"
            size="small"
            SelectProps={{ displayEmpty: true }}
            value={label}
            onChange={(event) => changeParams({ label: event.target.value })}
            sx={{ width: { xs: 1, sm: 160 } }}
          >
            <MenuItem value="">All labels</MenuItem>
            {SYSTEM_LABELS.map((value) => (
              <MenuItem key={value} value={value}>
                {value}
              </MenuItem>
            ))}
            {label && !SYSTEM_LABELS.includes(label) && (
              <MenuItem value={label}>{label}</MenuItem>
            )}
          </TextField>
          <TextField
            label="Frontmatter key"
            size="small"
            placeholder="metadata.owner"
            value={frontmatterKey}
            error={frontmatterKeyInvalid}
            helperText={
              frontmatterKeyInvalid
                ? "Use letters, digits, _ and -, with dots between nested keys."
                : undefined
            }
            inputProps={{ maxLength: LIMITS.MAX_FRONTMATTER_KEY }}
            onChange={(event) =>
              changeParams({ frontmatter_key: event.target.value })
            }
            sx={{ width: { xs: 1, sm: 180 } }}
          />
          <TextField
            id={frontmatterOpId}
            SelectProps={{
              SelectDisplayProps: {
                "aria-labelledby": `${frontmatterOpId}-label`,
              },
            }}
            select
            label="Match"
            size="small"
            value={frontmatterOp}
            sx={{ width: { xs: 1, sm: 160 } }}
            onChange={(event) =>
              changeParams({
                frontmatter_op: event.target.value,
                ...(FRONTMATTER_PRESENCE_OPS.includes(event.target.value)
                  ? { frontmatter_value: null }
                  : {}),
              })
            }
          >
            {FRONTMATTER_OPS.map((item) => (
              <MenuItem key={item.value} value={item.value}>
                {item.label}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            label="Value"
            size="small"
            value={presenceOp ? "" : frontmatterValue}
            disabled={presenceOp}
            inputProps={{ maxLength: LIMITS.MAX_FRONTMATTER_VALUE }}
            onChange={(event) =>
              changeParams({ frontmatter_value: event.target.value })
            }
            sx={{ width: { xs: 1, sm: 180 } }}
          />
          <TextField
            select
            label="Sort"
            size="small"
            value={`${sort}:${order}`}
            sx={{ width: { xs: 1, sm: 180 } }}
            onChange={(event) => {
              const [nextSort, nextOrder] = event.target.value.split(":");
              changeParams({ sort: nextSort, order: nextOrder });
            }}
          >
            <MenuItem value="updated:desc">Recently updated</MenuItem>
            <MenuItem value="updated:asc">Least recently updated</MenuItem>
            <MenuItem value="name:asc">Name A–Z</MenuItem>
            <MenuItem value="name:desc">Name Z–A</MenuItem>
            <MenuItem value="created:desc">Newest first</MenuItem>
            <MenuItem value="created:asc">Oldest first</MenuItem>
          </TextField>
          {/* The row it opens sits below the toolbar, not in a popover. */}
          <FilterTrigger
            label="More filters"
            count={evidenceCount}
            open={moreFiltersOpen}
            aria-haspopup={false}
            aria-controls={moreFiltersOpen ? moreFiltersId : undefined}
            aria-label={
              evidenceCount
                ? `More filters, ${evidenceCount} applied`
                : "More filters"
            }
            onClick={() => setMoreFiltersOpen((open) => !open)}
          />
          {/* The empty states carry their own Clear filters. */}
          {filtered && (rows.length > 0 || failed) && (
            <Button size="small" onClick={clearFilters}>
              Clear filters
            </Button>
          )}
        </ListToolbar>
      )}
      {!firstRun && moreFiltersOpen && (
        <LibraryEvidenceFilters
          id={moreFiltersId}
          params={params}
          traces={traces}
          content={content}
          chosenAgent={chosenAgent}
          onChange={changeParams}
          onChooseAgent={setChosenAgent}
          onSearchContent={(text) => {
            setContent(text);
            // A new phrase starts from the first page.
            changeParams({});
          }}
        />
      )}
      {/* Above the results, so it also explains a search with no matches. */}
      {!loading && !failed && contentWithheld > 0 && (
        <Typography variant="s3" color="text.secondary" role="status">
          {contentWithheldNotice(contentWithheld)}
        </Typography>
      )}
      {loading ? (
        <ContentSkeleton variant="rows" rows={6} label="Loading skills" />
      ) : outOfRange ? (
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
          title={
            tooBroad ? "This search is too broad." : "Couldn't load skills."
          }
          detail={
            tooBroad
              ? "Narrow it with a name, tag, label or agent, then try again."
              : "Your library is still saved. Try loading it again."
          }
          onRetry={() => {
            changeParams({ state: null }, false);
            query.refetch();
          }}
        />
      ) : firstRun ? (
        <LibraryEmptyState
          isViewer={!canWrite}
          onCreate={setNewTemplate}
          onImport={() => setImportOpen(true)}
        />
      ) : rows.length === 0 && count > 0 ? (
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
      ) : rows.length === 0 ? (
        <EmptyState
          variant="no-results"
          title="No skills match these filters."
          description="Try a different search or clear the filters."
          onClearFilters={clearFilters}
        />
      ) : (
        <Box sx={{ minWidth: 0 }}>
          {phone ? (
            <Stack
              component="ul"
              aria-label="Skills"
              sx={{ listStyle: "none", m: 0, p: 0 }}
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
          ) : (
            <Box
              sx={{
                height: rows.length * rowHeight + TABLE_HEADER_HEIGHT.default,
                "& .MuiDataGrid-row:last-child .MuiDataGrid-cell": {
                  borderBottom: 0,
                },
              }}
            >
              <DataTable
                columns={columns}
                data={rows}
                rowCount={count}
                rowHeight={rowHeight}
                onRowClick={openSkill}
              />
            </Box>
          )}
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
