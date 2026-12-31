import React, { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import Editor from "@monaco-editor/react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  LinearProgress,
  Tab,
  List,
  ListItemButton,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import { useDashboardList } from "src/hooks/useDashboards";
import OpenTopicsButton from "src/sections/insights-hub/OpenTopicsButton";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { errorMessage, sqlApi } from "./api";
import useSQLExecution from "./useSQLExecution";
import QueryResults from "./QueryResults";
import SaveQueryDialog from "./SaveQueryDialog";
import QueryHistoryDialog from "./QueryHistoryDialog";
import QueryProvenance from "./QueryProvenance";
import QueryEstimate from "./QueryEstimate";
import QueryExamples from "./QueryExamples";
import QueryCatalog from "./QueryCatalog";
import AtqlReference from "./AtqlReference";
import { getSQLCompletions } from "./sqlCompletions";
import { getATQLCompletions } from "./atqlCompletions";
import {
  ATQL_LANGUAGE_ID,
  atqlThemeName,
  registerAtqlLanguage,
} from "./atqlLanguage";
import { examplesFor, INITIAL_ATQL } from "./atqlTemplates";
import {
  dialectLabel,
  DIALECTS,
  isStandaloneAtql,
  normalizeDialect,
  showTreeQuery,
} from "./queryDialect";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import {
  ACTION_BUTTON_PROPS,
  ACTION_BUTTON_SX,
  CONTROL_HEIGHT,
  PRIMARY_BUTTON_PROPS,
  PRIMARY_BUTTON_SX,
  TAB_FOCUS_SX,
  visibilityIcon,
  visibilityLabel,
  warningText,
} from "./queryUiConfig";
import { DialectBadge, MetaLine, StatePill, TabLabel } from "./queryUi";
import {
  describeQueryWindow,
  getEditorHeight,
  getQueryPresentation,
  isPreviousQuery,
  SQL_EDITOR_LINE_HEIGHT,
  SQL_EDITOR_PADDING,
} from "./queryPresentation";

const INITIAL_SQL =
  "SELECT model, count() AS spans, sum(total_tokens) AS tokens\nFROM spans\nGROUP BY model\nORDER BY spans DESC";
const TABLE_CHART = { type: "table" };
// The editor keeps one of each per dialect, so switching never replaces a
// draft, the saved query it came from, or that query's chart.
const INITIAL_DRAFTS = { sql: INITIAL_SQL, atql: INITIAL_ATQL };
const NOTHING_OPEN = { sql: null, atql: null };
const TABLE_CHARTS = { sql: TABLE_CHART, atql: TABLE_CHART };
const DASHBOARD_NEEDS_SELECT =
  "Diagnostic ATQL commands can’t go on a dashboard. Use a SELECT query instead.";
// Each dialect has its own Monaco model, so undo never crosses the switch.
const modelPath = (projectId, dialect) => `sql-bench/${projectId}/${dialect}`;

export default function SQLQueryView() {
  const { observeId } = useParams();
  const [search] = useSearchParams();
  const theme = useTheme();
  const editor = useRef(null);
  const monacoRef = useRef(null);
  const completion = useRef(null);
  const catalogRef = useRef(null);
  const dialectRef = useRef("sql");
  const runAction = useRef(null);
  const runRef = useRef(null);
  const [catalog, setCatalog] = useState(null);
  const [libraryTab, setLibraryTab] = useState("catalog");
  const [librarySearch, setLibrarySearch] = useState("");
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [downloadAnchor, setDownloadAnchor] = useState(null);
  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl";
  catalogRef.current = catalog;
  useEffect(
    () => () => {
      completion.current?.dispose();
      runAction.current?.dispose();
      editor.current = null;
    },
    [],
  );
  const [dialect, setDialect] = useState("sql");
  const [draftByDialect, setDraftByDialect] = useState(INITIAL_DRAFTS);
  const [selectedByDialect, setSelectedByDialect] = useState(NOTHING_OPEN);
  const [chartByDialect, setChartByDialect] = useState(TABLE_CHARTS);
  const sql = draftByDialect[dialect];
  const selected = selectedByDialect[dialect];
  const standalone = isStandaloneAtql(dialect, sql);
  // A standalone command saves no chart, whatever ran before it in this draft.
  const chart = standalone ? TABLE_CHART : chartByDialect[dialect];
  dialectRef.current = dialect;
  const [hours, setHours] = useState(24);
  const [submitted, setSubmitted] = useState(null);
  const [saved, setSaved] = useState([]);
  const [offset, setOffset] = useState(0);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [dialog, setDialog] = useState("");
  const [name, setName] = useState("");
  const [visibility, setVisibility] = useState("private");
  const [dashboardId, setDashboardId] = useState("");
  const [saving, setSaving] = useState(false);
  const [history, setHistory] = useState([]);
  const { data: dashboards = [] } = useDashboardList();
  const {
    job,
    busy,
    error: queryError,
    run,
    cancel,
  } = useSQLExecution(observeId);
  const loadSaved = useCallback(
    async (page = 0) => {
      const result = await sqlApi.saved(observeId, page);
      setSaved(result.items);
      setMore(result.has_more);
      setOffset(page);
    },
    [observeId],
  );
  // Every explicit load (saved query, link, history, example, Inspect Tree)
  // shows its own dialect and replaces only that dialect's draft.
  const openQuery = useCallback(
    (query, { selected: opened = null, chart = TABLE_CHART } = {}) => {
      const target = normalizeDialect(query.dialect);
      setDialect(target);
      setDraftByDialect((value) => ({ ...value, [target]: query.sql }));
      setSelectedByDialect((value) => ({ ...value, [target]: opened }));
      setChartByDialect((value) => ({ ...value, [target]: chart }));
    },
    [],
  );
  const openSaved = useCallback(
    (query) => {
      openQuery(query, { selected: query, chart: query.chart });
      setHours(query.window_hours);
    },
    [openQuery],
  );
  // The editor component disposes only the model on screen. A leftover one would
  // bring its old text back the next time this project's page opens.
  useEffect(
    () => () => {
      const monaco = monacoRef.current;
      if (!monaco) return;
      DIALECTS.forEach(({ value }) =>
        monaco.editor
          .getModel(monaco.Uri.parse(modelPath(observeId, value)))
          ?.dispose(),
      );
    },
    [observeId],
  );
  useEffect(() => {
    let current = true;
    setSaved([]);
    setCatalog(null);
    setDialect("sql");
    setDraftByDialect(INITIAL_DRAFTS);
    setSelectedByDialect(NOTHING_OPEN);
    setChartByDialect(TABLE_CHARTS);
    setError("");
    setHistory([]);
    setLibrarySearch("");
    setLibraryTab("catalog");
    Promise.all([sqlApi.catalog(observeId), sqlApi.saved(observeId)])
      .then(([schema, queries]) => {
        if (current) {
          setCatalog(schema);
          setSaved(queries.items);
          setMore(queries.has_more);
          setOffset(0);
        }
      })
      .catch((e) => current && setError(errorMessage(e)));
    const id = search.get("saved");
    if (id)
      sqlApi
        .getSaved(observeId, id)
        .then((value) => current && openSaved(value))
        .catch((e) => current && setError(errorMessage(e)));
    else if (search.get("dialect") === "atql") {
      // "Inspect Tree in ATQL" in Trace Detail links here. A link carries a trace
      // ID and never a query, and it is for the reader to run what it opens.
      const trace = search.get("trace");
      const tree = showTreeQuery(trace);
      if (tree) openQuery({ sql: tree, dialect: "atql" });
      else setDialect("atql");
      if (trace && !tree) setError("This link has no valid trace ID.");
    }
    return () => {
      current = false;
    };
  }, [observeId, search, openSaved, openQuery]);
  const executionUnavailable = catalog?.query_execution_available === false;
  const executionUnavailableReason =
    catalog?.query_unavailable_reason ||
    "Query execution is not configured for this workspace. Configure the dedicated read-only TrajectDB connection first.";
  const submit = (query, { stored = null, reuse = true } = {}) => {
    if (executionUnavailable) return;
    // run clears the previous job synchronously and ignores superseded replies.
    // Capture the project/window here; the returned job supplies the SQL that ran.
    setSubmitted({ ...query, projectId: observeId });
    const end = new Date();
    const window = {
      start: new Date(end.getTime() - query.hours * 3600000).toISOString(),
      end: end.toISOString(),
    };
    if (stored && stored.sql === query.sql) {
      // Reauthorize the stored definition and bypass ad-hoc result reuse.
      run({ saved_query_id: stored.id, ...window }, true);
    } else {
      // Edits are an ad-hoc query, never silently execute the stored SQL.
      run({ sql: query.sql, dialect: query.dialect, ...window, reuse });
    }
  };
  const execute = (reuse = true) =>
    submit({ sql, dialect, hours }, { stored: selected, reuse });
  // The displayed result may belong to the dialect that is not being edited.
  const resultDialect = normalizeDialect(
    job?.dialect ?? job?.result?.dialect ?? submitted?.dialect,
  );
  const updateChart = useCallback(
    (value) =>
      setChartByDialect((charts) => ({ ...charts, [resultDialect]: value })),
    [resultDialect],
  );
  runRef.current = () => {
    if (!busy && catalog && !executionUnavailable && sql.trim()) execute();
  };
  // Replaces a draft with a new, unsaved query, so saving it never overwrites
  // the saved query that was open. Undo restores.
  const replaceDraft = (query, message) => {
    const target = normalizeDialect(query.dialect);
    const previous = {
      sql: draftByDialect[target],
      selected: selectedByDialect[target],
      chart: chartByDialect[target],
    };
    openQuery(query);
    enqueueSnackbar(message, {
      action: (key) => (
        <Button
          size="small"
          color="inherit"
          onClick={() => {
            openQuery({ sql: previous.sql, dialect: target }, previous);
            setDialect(dialect);
            closeSnackbar(key);
          }}
        >
          Undo
        </Button>
      ),
    });
  };
  const inspectTree = (traceId) => {
    const query = {
      sql: showTreeQuery(traceId),
      dialect: "atql",
      // The trace came from the submitted window, not from a later selection.
      hours: submitted.hours,
    };
    replaceDraft(query, "Opened the trace tree in ATQL");
    setHours(query.hours);
    submit(query);
  };
  const insert = (text) => {
    if (!editor.current) return;
    editor.current.pushUndoStop();
    editor.current.executeEdits("catalog", [
      { range: editor.current.getSelection(), text },
    ]);
    editor.current.pushUndoStop();
    editor.current.focus();
    setLibraryOpen(false);
  };
  const mountEditor = (instance, monaco) => {
    editor.current = instance;
    monacoRef.current = monaco;
    completion.current?.dispose();
    runAction.current?.dispose();
    runAction.current = instance.addAction({
      id: "sql-workbench-run",
      label: "Run query",
      keybindings: [monaco.KeyMod.CtrlCmd | monaco.KeyCode.Enter],
      run: () => runRef.current?.(),
    });
    completion.current = monaco.languages.registerCompletionItemProvider(
      ["sql", ATQL_LANGUAGE_ID],
      {
        triggerCharacters: [".", "`"],
        provideCompletionItems: (model, position) => {
          // Language providers are global; do not leak this project's catalog
          // into another SQL editor mounted on the same page.
          if (model !== instance.getModel()) return { suggestions: [] };
          const complete =
            dialectRef.current === "atql"
              ? getATQLCompletions
              : getSQLCompletions;
          const result = complete(
            model.getValue(),
            model.getOffsetAt(position),
            catalogRef.current?.datasets,
          );
          const start = model.getPositionAt(result.from);
          const end = model.getPositionAt(result.to);
          return {
            suggestions: result.suggestions.map(({ snippet, ...item }) => ({
              ...item,
              ...(snippet && {
                insertTextRules:
                  monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet,
              }),
              kind: monaco.languages.CompletionItemKind[item.kind],
              range: {
                startLineNumber: start.lineNumber,
                endLineNumber: end.lineNumber,
                startColumn: start.column,
                endColumn: end.column,
              },
            })),
          };
        },
      },
    );
  };
  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const persist = selected?.is_owner
        ? (data) => sqlApi.update(selected.id, data)
        : sqlApi.save;
      const value = await persist({
        project_id: observeId,
        name,
        sql,
        dialect,
        visibility,
        chart,
        window_hours: hours,
      });
      setSelectedByDialect((opened) => ({ ...opened, [dialect]: value }));
      await loadSaved();
      setDialog("");
      // Land on the saved list so the new or updated query is in view.
      setLibraryTab("saved");
      setLibrarySearch("");
      enqueueSnackbar("Query saved", { variant: "success" });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setSaving(false);
    }
  };
  const download = async (format) => {
    try {
      const blob = await sqlApi.download(submitted.projectId, job.id, format);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `query-results.${format}`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      setError(errorMessage(e));
    }
  };
  const addWidget = async () => {
    setSaving(true);
    try {
      await sqlApi.addWidget(observeId, selected.id, dashboardId);
      setDialog("");
      enqueueSnackbar("Query added to dashboard", { variant: "success" });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setSaving(false);
    }
  };
  const examples = examplesFor(dialect, catalog?.examples);
  // Saving an opened query you own replaces it, so the dialog says so.
  const updatingSaved = Boolean(selected?.is_owner);
  const addToDashboardDisabled =
    standalone ||
    !catalog?.can_save ||
    selected?.visibility !== "project" ||
    selected?.sql !== sql;
  return (
    <Box sx={{ p: 2, minWidth: 0, maxWidth: "100%" }}>
      <Stack spacing={1.5}>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
          gap={1}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              component="h1"
              sx={{ typography: "m3", fontWeight: "fontWeightSemiBold" }}
            >
              Query
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Read-only TrajectDB {dialectLabel(dialect)} · Project scoped
            </Typography>
          </Box>
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <MetaLine
              role="group"
              aria-label="Query limits"
              icon="solar:info-circle-linear"
              title="Each run stops after 30 seconds and returns at most 10,000 rows or 8 MB of results."
              parts={["30 s timeout", "10,000-row limit", "8 MB result limit"]}
            />
            <OpenTopicsButton projectId={observeId} />
          </Stack>
        </Stack>
        {catalog?.identity_semantics && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="flex-start"
            sx={{
              px: 1.5,
              py: 1,
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              width={14}
              sx={{ color: "text.secondary", mt: "1px", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {catalog.identity_semantics}
            </Typography>
          </Stack>
        )}
        {executionUnavailable && (
          <Alert severity="warning">{executionUnavailableReason}</Alert>
        )}
        {/* What a run says is shown once, where its results would be. */}
        {error && (
          <Alert severity="error" onClose={() => setError("")}>
            {error}
          </Alert>
        )}
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              md: "300px minmax(0, 1fr)",
              xl: "320px minmax(0, 1fr)",
            },
            bgcolor: "background.paper",
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
          }}
        >
          <Box
            component="aside"
            aria-label="Query library"
            sx={{
              minWidth: 0,
              // Width and style only: a responsive border shorthand resets the colour to the text colour.
              borderStyle: "solid",
              borderWidth: 0,
              borderRightWidth: { md: 1 },
              borderBottomWidth: { xs: 1, md: 0 },
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <CustomTabs
              value={libraryTab}
              onChange={(_, value) => {
                setLibraryTab(value);
                setLibrarySearch("");
                setLibraryOpen(true);
              }}
              // The three tabs share the narrow library column evenly.
              variant="fullWidth"
              aria-label="Query library views"
            >
              {[
                ["catalog", "Catalog", catalog?.datasets?.length],
                ["examples", "Examples", examples.length],
                ["saved", "Saved", saved.length],
              ].map(([value, label, count]) => (
                <Tab
                  key={value}
                  value={value}
                  aria-label={label}
                  label={
                    <TabLabel
                      label={label}
                      count={count}
                      hasMore={value === "saved" && more}
                    />
                  }
                  id={`query-library-${value}`}
                  aria-controls={`query-panel-${value}`}
                  sx={{
                    // Production disables ripples. Inset focus stays visible
                    // inside the scroller, independently of tab selection.
                    "&.Mui-focusVisible": {
                      outline: "2px solid",
                      outlineColor: "text.primary",
                      outlineOffset: "-3px",
                    },
                  }}
                />
              ))}
            </CustomTabs>
            <Button
              {...ACTION_BUTTON_PROPS}
              onClick={() => setLibraryOpen((value) => !value)}
              aria-expanded={libraryOpen}
              aria-controls="query-library-content"
              sx={{
                ...ACTION_BUTTON_SX,
                display: { xs: "flex", md: "none" },
                mx: 1.5,
                my: 1,
              }}
            >
              {libraryOpen
                ? "Hide library"
                : "Browse datasets, examples & saved queries"}
            </Button>
            <Box
              id="query-library-content"
              sx={{
                display: { xs: libraryOpen ? "block" : "none", md: "block" },
              }}
            >
              <Box sx={{ p: 1.5 }}>
                {/* The platform search field (FormSearchField): icon, no
                    floating label; the label stays for assistive tech. */}
                <FormSearchField
                  fullWidth
                  type="search"
                  placeholder={
                    libraryTab === "catalog"
                      ? "Search datasets, columns, types"
                      : libraryTab === "saved"
                        ? "Search saved queries"
                        : "Search examples"
                  }
                  searchQuery={librarySearch}
                  onChange={(event) => setLibrarySearch(event.target.value)}
                  inputProps={{
                    "aria-label":
                      libraryTab === "catalog"
                        ? "Search catalog"
                        : libraryTab === "examples"
                          ? "Search examples"
                          : "Search saved queries",
                    "aria-controls": `query-panel-${libraryTab}`,
                  }}
                  sx={{ "& .MuiInputBase-input": { typography: "s2" } }}
                />
              </Box>
              <Box
                sx={{
                  maxHeight: { xs: 280, md: "min(65vh, 680px)" },
                  overflowY: "auto",
                  overflowX: "hidden",
                  overscrollBehavior: "contain",
                }}
              >
                <Box
                  role="tabpanel"
                  id="query-panel-catalog"
                  aria-labelledby="query-library-catalog"
                  hidden={libraryTab !== "catalog"}
                >
                  {!catalog && !error && (
                    <CircularProgress
                      size={20}
                      aria-label="Loading catalog"
                      sx={{ m: 2 }}
                    />
                  )}
                  {!catalog && error && (
                    <Typography sx={{ p: 2, typography: "s2" }}>
                      Catalog unavailable. Reload this page to try again.
                    </Typography>
                  )}
                  {catalog && dialect === "atql" && (
                    <AtqlReference search={librarySearch} onInsert={insert} />
                  )}
                  {catalog && (
                    <QueryCatalog
                      datasets={catalog.datasets}
                      search={librarySearch}
                      onInsert={insert}
                    />
                  )}
                  {catalog && (
                    <Typography
                      sx={{
                        display: "block",
                        px: 2,
                        py: 1.5,
                        typography: "s3",
                        color: "text.disabled",
                      }}
                    >
                      Project catalog · v{catalog.version || 1}
                    </Typography>
                  )}
                </Box>
                <Box
                  role="tabpanel"
                  id="query-panel-examples"
                  aria-labelledby="query-library-examples"
                  hidden={libraryTab !== "examples"}
                >
                  <QueryExamples
                    examples={examples}
                    dialect={dialect}
                    datasets={catalog?.datasets}
                    onUse={(example) => {
                      replaceDraft(
                        example,
                        `Inserted example: ${example.title}`,
                      );
                      editor.current?.focus();
                      setLibraryOpen(false);
                    }}
                    search={librarySearch}
                  />
                  {!examples.length && (
                    <Typography
                      sx={{ p: 2, typography: "s2", color: "text.secondary" }}
                    >
                      No examples available for this catalog. Start with a
                      dataset in Catalog.
                    </Typography>
                  )}
                </Box>
                <Box
                  role="tabpanel"
                  id="query-panel-saved"
                  aria-labelledby="query-library-saved"
                  hidden={libraryTab !== "saved"}
                >
                  <Typography
                    sx={{
                      display: "block",
                      px: 2,
                      pb: 1,
                      typography: "s3",
                      color: "text.secondary",
                    }}
                  >
                    Saved queries · Search this page
                  </Typography>
                  <List dense disablePadding aria-label="Saved queries">
                    {saved
                      .filter((query) =>
                        `${query.name} ${query.sql}`
                          .toLowerCase()
                          .includes(librarySearch.trim().toLowerCase()),
                      )
                      .map((query) => (
                        <ListItemButton
                          key={query.id}
                          selected={selected?.id === query.id}
                          onClick={() => {
                            openSaved(query);
                            editor.current?.focus();
                            setLibraryOpen(false);
                          }}
                          sx={{
                            px: 2,
                            py: 1,
                            borderTop: 1,
                            borderColor: "divider",
                          }}
                        >
                          <ListItemText
                            primary={query.name}
                            secondary={
                              <Stack
                                direction="row"
                                alignItems="center"
                                gap={0.75}
                              >
                                <DialectBadge dialect={query.dialect} />
                                <MetaLine
                                  icon={visibilityIcon(query.visibility)}
                                  parts={[
                                    visibilityLabel(query.visibility),
                                    query.window_hours &&
                                      describeQueryWindow(query.window_hours),
                                  ]}
                                />
                              </Stack>
                            }
                            primaryTypographyProps={{
                              sx: {
                                typography: "s2",
                                fontWeight: "fontWeightSemiBold",
                                overflowWrap: "anywhere",
                                mb: 0.5,
                              },
                            }}
                            secondaryTypographyProps={{ component: "div" }}
                          />
                        </ListItemButton>
                      ))}
                  </List>
                  {!saved.length && (
                    <Typography
                      sx={{
                        display: "block",
                        p: 2,
                        typography: "s2",
                        color: "text.secondary",
                      }}
                    >
                      Save a query to revisit it or share it with project
                      members.
                    </Typography>
                  )}
                  {saved.length > 0 &&
                    !saved.some((query) =>
                      `${query.name} ${query.sql}`
                        .toLowerCase()
                        .includes(librarySearch.trim().toLowerCase()),
                    ) && (
                      <Typography role="status" sx={{ p: 2, typography: "s2" }}>
                        No matching saved queries on this page.
                      </Typography>
                    )}
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    sx={{ px: 2, py: 1.5 }}
                  >
                    <Button
                      {...ACTION_BUTTON_PROPS}
                      sx={ACTION_BUTTON_SX}
                      startIcon={<Iconify icon="solar:alt-arrow-left-linear" />}
                      disabled={!offset}
                      onClick={() =>
                        loadSaved(Math.max(0, offset - 20)).catch((e) =>
                          setError(errorMessage(e)),
                        )
                      }
                    >
                      Previous
                    </Button>
                    <Typography
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      Page {offset / 20 + 1}
                    </Typography>
                    <Button
                      {...ACTION_BUTTON_PROPS}
                      sx={ACTION_BUTTON_SX}
                      endIcon={<Iconify icon="solar:alt-arrow-right-linear" />}
                      disabled={!more}
                      onClick={() =>
                        loadSaved(offset + 20).catch((e) =>
                          setError(errorMessage(e)),
                        )
                      }
                    >
                      Next
                    </Button>
                  </Stack>
                </Box>
              </Box>
            </Box>
          </Box>
          <Stack sx={{ minWidth: 0 }}>
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              gap={1}
              sx={{
                px: 1.5,
                py: 1,
                borderBottom: 1,
                borderColor: "divider",
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                gap={0.75}
                flexWrap="wrap"
                useFlexGap
                sx={{ minWidth: 0 }}
              >
                <Iconify
                  icon="solar:code-linear"
                  width={14}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: "fontWeightSemiBold",
                    overflowWrap: "anywhere",
                  }}
                >
                  {selected?.name || "Unsaved query"}
                </Typography>
                {selected && selected.sql !== sql && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    sx={{ color: warningText }}
                  >
                    <Iconify icon="solar:pen-linear" width={11} />
                    <Typography
                      component="span"
                      sx={{
                        typography: "s3",
                        fontWeight: "fontWeightSemiBold",
                        color: "inherit",
                      }}
                    >
                      Edited
                    </Typography>
                  </Stack>
                )}
                {selected && (
                  <MetaLine
                    icon={visibilityIcon(selected.visibility)}
                    parts={[visibilityLabel(selected.visibility)]}
                  />
                )}
              </Stack>
            </Stack>
            <Stack
              direction="row"
              gap={1}
              flexWrap="wrap"
              useFlexGap
              alignItems="center"
              sx={{
                px: 1.5,
                py: 1.25,
                borderBottom: 1,
                borderColor: "divider",
              }}
            >
              <SegmentedTabs
                value={dialect}
                onChange={(_, value) => value && setDialect(value)}
                aria-label="Query language"
              >
                {DIALECTS.map(({ value, label }) => (
                  <Tab
                    key={value}
                    value={value}
                    label={label}
                    title={
                      value === "atql"
                        ? "SQL plus trajectory patterns, text and similarity search, trace trees and clustering"
                        : undefined
                    }
                    sx={TAB_FOCUS_SX}
                  />
                ))}
              </SegmentedTabs>
              <TextField
                select
                size="small"
                value={hours}
                onChange={(e) => setHours(Number(e.target.value))}
                SelectProps={{
                  SelectDisplayProps: {
                    "aria-label": "Time window",
                    title: "Time window",
                  },
                }}
                InputProps={{
                  startAdornment: (
                    <Iconify
                      icon="solar:calendar-linear"
                      width={14}
                      sx={{ color: "text.secondary", mr: 1, flexShrink: 0 }}
                    />
                  ),
                  sx: { typography: "s2", height: CONTROL_HEIGHT },
                }}
                sx={{ width: { xs: "100%", sm: 160 }, flexShrink: 0 }}
              >
                {[1, 24, 168, 744].map((value) => (
                  <MenuItem key={value} value={value}>
                    {value === 1
                      ? "Last hour"
                      : describeQueryWindow(value).replace(/^last/, "Last")}
                  </MenuItem>
                ))}
              </TextField>
              <Button
                {...PRIMARY_BUTTON_PROPS}
                startIcon={<Iconify icon="solar:play-bold" />}
                sx={{ ...PRIMARY_BUTTON_SX, px: 1.75 }}
                onClick={() => execute()}
                title={
                  executionUnavailable
                    ? executionUnavailableReason
                    : `Run query (${shortcut}+Enter)`
                }
                aria-keyshortcuts={
                  shortcut === "⌘" ? "Meta+Enter" : "Control+Enter"
                }
                disabled={
                  busy || !catalog || executionUnavailable || !sql.trim()
                }
              >
                Run query
              </Button>
              <Button
                {...ACTION_BUTTON_PROPS}
                sx={ACTION_BUTTON_SX}
                startIcon={<Iconify icon="solar:stop-circle-linear" />}
                onClick={cancel}
                disabled={!busy || !job}
              >
                Cancel query
              </Button>
              <Box sx={{ flex: 1 }} />
              <Button
                {...ACTION_BUTTON_PROPS}
                sx={ACTION_BUTTON_SX}
                startIcon={<Iconify icon="solar:diskette-linear" />}
                disabled={!catalog?.can_save || !sql.trim()}
                onClick={() => {
                  setName(selected?.name || "");
                  setVisibility(selected?.visibility || "private");
                  setDialog("save");
                }}
              >
                Save query
              </Button>
            </Stack>
            <Editor
              key={observeId}
              height={getEditorHeight(sql.split("\n").length)}
              path={modelPath(observeId, dialect)}
              language={dialect === "atql" ? ATQL_LANGUAGE_ID : "sql"}
              value={sql}
              onChange={(value) =>
                setDraftByDialect((drafts) => ({
                  ...drafts,
                  [dialect]: value || "",
                }))
              }
              theme={
                dialect === "atql"
                  ? atqlThemeName(theme.palette.mode)
                  : theme.palette.mode === "dark"
                    ? "vs-dark"
                    : "light"
              }
              beforeMount={registerAtqlLanguage}
              onMount={mountEditor}
              options={{
                minimap: { enabled: false },
                fontSize: 13,
                lineHeight: SQL_EDITOR_LINE_HEIGHT,
                padding: {
                  top: SQL_EDITOR_PADDING,
                  bottom: SQL_EDITOR_PADDING,
                },
                lineNumbersMinChars: 3,
                fontFamily: "monospace",
                // The existing loader uses Monaco 0.43's boolean option.
                wordBasedSuggestions: false,
                quickSuggestions: {
                  other: true,
                  comments: false,
                  // A TRAJECTORY pattern is a string; other strings get none.
                  strings: dialect === "atql",
                },
                scrollBeyondLastLine: false,
                wordWrap: "on",
                ariaLabel: `${dialectLabel(dialect)} query editor`,
                automaticLayout: true,
                tabSize: 2,
              }}
            />
            <Stack
              role="group"
              aria-label="Query editor hints"
              direction="row"
              alignItems="baseline"
              flexWrap="wrap"
              useFlexGap
              columnGap={1.5}
              sx={{ px: 1.5, py: 0.75, borderTop: 1, borderColor: "divider" }}
            >
              <Stack
                direction="row"
                flexWrap="wrap"
                useFlexGap
                gap={1.5}
                alignItems="center"
              >
                <Iconify
                  icon="solar:keyboard-linear"
                  width={13}
                  sx={{ color: "text.disabled" }}
                />
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {shortcut}+Enter to run
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  Ctrl+Space for suggestions
                </Typography>
              </Stack>
              <QueryEstimate
                projectId={observeId}
                sql={sql}
                dialect={dialect}
                hours={hours}
                enabled={Boolean(catalog)}
              />
            </Stack>
            <Stack
              role="group"
              aria-label="Results toolbar"
              direction="row"
              gap={1}
              flexWrap="nowrap"
              alignItems="center"
              sx={{
                px: 1.5,
                py: 0.75,
                borderTop: 1,
                borderBottom: 1,
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              <Stack
                role="group"
                aria-label="Result summary"
                justifyContent="center"
                // Reserve the 22px title + 18px provenance in both states.
                sx={{ flex: 1, minHeight: 40 }}
              >
                <Stack direction="row" gap={1} alignItems="center">
                  <Typography
                    component="h2"
                    sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}
                  >
                    Results
                  </Typography>
                  <StatePill
                    state={
                      busy
                        ? job?.state || "submitting"
                        : job?.state || (queryError ? "failed" : undefined)
                    }
                    role="status"
                  >
                    {busy
                      ? `Query ${job?.state || "submitting"}…`
                      : job?.state || (queryError ? "failed" : "Ready")}
                  </StatePill>
                </Stack>
                {job &&
                  isPreviousQuery(
                    submitted && {
                      ...submitted,
                      // Saved definitions may change after this editor opens.
                      sql: job.sql ?? submitted.sql,
                      dialect: resultDialect,
                    },
                    { sql, dialect, projectId: observeId, hours },
                  ) && (
                    <Typography
                      aria-label={`Previous query results · ${describeQueryWindow(submitted.hours)} — Run to update`}
                      title={`Previous query results · ${describeQueryWindow(submitted.hours)} — Run to update`}
                      sx={{
                        whiteSpace: "nowrap",
                        typography: "s3",
                        color: warningText,
                        mt: 0.25,
                      }}
                    >
                      Previous · {describeQueryWindow(submitted.hours)} — Run to
                      update
                    </Typography>
                  )}
              </Stack>
              <Stack
                role="group"
                aria-label="Result actions"
                direction="row"
                gap={1}
                flexWrap="nowrap"
                sx={{
                  flexShrink: 0,
                  "& .MuiButton-root": { whiteSpace: "nowrap" },
                }}
              >
                <Button
                  {...ACTION_BUTTON_PROPS}
                  sx={ACTION_BUTTON_SX}
                  startIcon={
                    <Iconify icon="solar:download-minimalistic-linear" />
                  }
                  endIcon={<Iconify icon="solar:alt-arrow-down-linear" />}
                  aria-haspopup="menu"
                  aria-expanded={Boolean(downloadAnchor)}
                  aria-controls={
                    downloadAnchor ? "query-download-menu" : undefined
                  }
                  disabled={job?.state !== "succeeded" || job.expired}
                  onClick={(event) => setDownloadAnchor(event.currentTarget)}
                >
                  Download
                </Button>
                <Menu
                  id="query-download-menu"
                  anchorEl={downloadAnchor}
                  open={Boolean(downloadAnchor)}
                  onClose={() => setDownloadAnchor(null)}
                  anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                  transformOrigin={{ vertical: "top", horizontal: "right" }}
                  slotProps={{ paper: { sx: { mt: 0.5, minWidth: 220 } } }}
                >
                  {[
                    [
                      "csv",
                      "CSV",
                      "solar:file-text-linear",
                      "Opens in spreadsheets",
                    ],
                    [
                      "parquet",
                      "Parquet",
                      "solar:database-linear",
                      "Typed columns for data tools",
                    ],
                  ].map(([format, label, icon, hint]) => (
                    <MenuItem
                      key={format}
                      aria-label={label}
                      onClick={() => {
                        setDownloadAnchor(null);
                        download(format);
                      }}
                      sx={{ gap: 1.25, py: 1 }}
                    >
                      <Iconify
                        icon={icon}
                        width={14}
                        sx={{ color: "text.secondary", flexShrink: 0 }}
                      />
                      <Box>
                        <Typography
                          sx={{
                            typography: "s2",
                            fontWeight: "fontWeightSemiBold",
                          }}
                        >
                          {label}
                        </Typography>
                        <Typography
                          sx={{ typography: "s3", color: "text.subtitle" }}
                        >
                          {hint}
                        </Typography>
                      </Box>
                    </MenuItem>
                  ))}
                </Menu>
                {/* A disabled button shows no title, so its wrapper does. */}
                <Box
                  component="span"
                  title={standalone ? DASHBOARD_NEEDS_SELECT : undefined}
                >
                  <Button
                    // Quiet while unavailable so the permanently disabled state
                    // does not read as an outlined call to action.
                    variant={addToDashboardDisabled ? "text" : "outlined"}
                    size="small"
                    sx={ACTION_BUTTON_SX}
                    startIcon={<Iconify icon="solar:widget-add-linear" />}
                    disabled={addToDashboardDisabled}
                    onClick={() => setDialog("dashboard")}
                  >
                    Add to dashboard
                  </Button>
                </Box>
                <Button
                  size="small"
                  sx={{ ...ACTION_BUTTON_SX, color: "text.secondary" }}
                  startIcon={<Iconify icon="solar:history-linear" />}
                  onClick={async () => {
                    try {
                      const value = await sqlApi.history(observeId);
                      setHistory(value.items);
                      setDialog("history");
                    } catch (e) {
                      setError(errorMessage(e));
                    }
                  }}
                >
                  History
                </Button>
              </Stack>
            </Stack>
            <QueryProvenance
              finishedAt={job?.finished_at}
              reused={job?.reused}
              onRefresh={() => execute(false)}
              disabled={busy || !catalog || executionUnavailable || !sql.trim()}
            />
            {busy && <LinearProgress aria-label="Query in progress" />}
            <Box
              sx={{ p: { xs: 1.5, md: 2 }, minHeight: 180, minWidth: 0 }}
              aria-busy={busy}
            >
              {job?.error || queryError ? (
                <Alert severity="error">{job?.error || queryError}</Alert>
              ) : job?.expired ? (
                <Alert severity="info">
                  These results expired. Run the query again.
                </Alert>
              ) : (
                <QueryResults
                  key={job?.id || "empty"}
                  result={job?.result}
                  presentation={getQueryPresentation({
                    state: job?.state,
                    busy,
                  })}
                  showEditorGuidance={!job && !queryError}
                  chart={chartByDialect[resultDialect]}
                  onChartChange={updateChart}
                  onInspectTree={inspectTree}
                />
              )}
            </Box>
            {selected && (
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                useFlexGap
                gap={1}
                sx={{ px: 2, py: 1.25, borderTop: 1, borderColor: "divider" }}
              >
                <Typography
                  sx={{
                    typography: "s2",
                    color: "text.secondary",
                    flex: 1,
                    minWidth: 200,
                  }}
                >
                  {selected.visibility === "project"
                    ? "Project members only. Each person runs with their current access."
                    : "Only you can open this saved query."}
                  {standalone && ` ${DASHBOARD_NEEDS_SELECT}`}
                </Typography>
                {selected.visibility === "project" && (
                  <Button
                    {...ACTION_BUTTON_PROPS}
                    sx={ACTION_BUTTON_SX}
                    startIcon={<Iconify icon="solar:link-linear" />}
                    onClick={() =>
                      navigator.clipboard
                        .writeText(
                          `${window.location.origin}${window.location.pathname}?saved=${selected.id}`,
                        )
                        .then(() => enqueueSnackbar("Query link copied"))
                        .catch(() =>
                          setError(
                            "Clipboard unavailable. Copy the saved-query URL from your browser.",
                          ),
                        )
                    }
                  >
                    Copy query link
                  </Button>
                )}
                {selected.can_manage && (
                  <Button
                    {...ACTION_BUTTON_PROPS}
                    color="error"
                    sx={ACTION_BUTTON_SX}
                    startIcon={<Iconify icon="solar:trash-bin-trash-linear" />}
                    onClick={() => setDialog("delete")}
                  >
                    Delete saved query
                  </Button>
                )}
              </Stack>
            )}
          </Stack>
        </Box>
      </Stack>
      <SaveQueryDialog
        open={dialog === "save"}
        onClose={() => setDialog("")}
        onSave={save}
        updatingSaved={updatingSaved}
        selectedName={selected?.name}
        name={name}
        onNameChange={setName}
        visibility={visibility}
        onVisibilityChange={setVisibility}
        saving={saving}
        error={error}
        sql={sql}
        dialect={dialect}
        hours={hours}
        chart={chart}
      />
      <ModalWrapper
        open={dialog === "dashboard"}
        onClose={() => setDialog("")}
        title="Add to dashboard"
        subTitle="The widget reruns this saved query with each viewer’s project permissions."
        actionBtnTitle="Add query"
        actionBtnProps={{ color: "inherit" }}
        onSubmit={addWidget}
        isValid={Boolean(dashboardId)}
        isLoading={saving}
        modalWidth="480px"
      >
        <Stack spacing={1.5}>
          {error && <Alert severity="error">{error}</Alert>}
          <TextField
            select
            fullWidth
            size="small"
            label="Dashboard"
            value={dashboardId}
            onChange={(e) => setDashboardId(e.target.value)}
          >
            {dashboards.map((d) => (
              <MenuItem key={d.id} value={d.id}>
                {d.name}
              </MenuItem>
            ))}
          </TextField>
          {!dashboards.length && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              No dashboards yet. Create one in Dashboards first.
            </Typography>
          )}
        </Stack>
      </ModalWrapper>
      <ModalWrapper
        open={dialog === "delete"}
        onClose={() => setDialog("")}
        title="Delete saved query?"
        subTitle="Dashboard widgets using this query will stop running. Existing personal results keep their normal expiry."
        actionBtnTitle="Delete query"
        cancelBtnTitle="Keep query"
        actionBtnProps={{ color: "error" }}
        isValid
        isLoading={saving}
        modalWidth="440px"
        onSubmit={async () => {
          setSaving(true);
          setError("");
          try {
            await sqlApi.remove(observeId, selected.id);
            setSelectedByDialect((opened) => ({ ...opened, [dialect]: null }));
            await loadSaved();
            setDialog("");
          } catch (e) {
            setError(errorMessage(e));
          } finally {
            setSaving(false);
          }
        }}
      >
        {error ? <Alert severity="error">{error}</Alert> : null}
      </ModalWrapper>
      <QueryHistoryDialog
        open={dialog === "history"}
        onClose={() => setDialog("")}
        history={history}
        onSelect={(query) => {
          openQuery(query);
          setDialog("");
        }}
      />
    </Box>
  );
}
