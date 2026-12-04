import PropTypes from "prop-types";
import ImprovementMetricsStrip from "./ImprovementMetricsStrip";
import NewImprovement from "./NewImprovement";
import VerifyChangeDrawer from "./VerifyChangeDrawer";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams, useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Checkbox,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  InputAdornment,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { neutralCheckboxSx } from "../components/primitives";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { DataTable } from "src/components/data-table";
import { ObjectFilterPanel } from "src/components/filter";
import { useSimStore, useConnectedAgents } from "../store";
import { useIntegrations } from "../_mock/integrations";
import { improvementRowsOf, sourceRunOf } from "./improvementRows";
import { formatCreatedAt, modalityOfSurface } from "./improvementSources";
import StatusPill from "./ImprovementStatusPill";
import { ROW_HEIGHT as DS_ROW_HEIGHT } from "src/theme/sizes";
import EpochMoreMenu from "./EpochMoreMenu";
import ClosableDialog from "../components/ClosableDialog";
import { agentIdOf, envAgentKey } from "../_mock/agentRegistry";
import { agentStatusOf } from "../_mock/agentLifecycle";
import { paths } from "src/routes/paths";
import GroupHeaderLabel from "src/pages/dashboard/error-feed/components/GroupHeaderLabel";

const compactInputSx = {
  "& .MuiInputBase-root": { typography: "s2", height: 32 },
  "& .MuiOutlinedInput-input": { py: 0 },
};
const ROW_HEIGHT = DS_ROW_HEIGHT.default;
const HEADER_HEIGHT = 40;
const GROUP_ID = "group:";

/* Epochs under their environment, in the order the list puts them: an
   environment comes where its newest epoch would — Error Feed's grouping
   of issues by project. Each group leads with its own header row; a closed
   group keeps only that row. */
const withEnvGroups = (rows, closed = new Set()) => {
  const groups = new Map();
  rows.forEach((r) => {
    const key = r.envId || "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(r);
  });
  return [...groups].flatMap(([envId, items]) => [
    {
      id: `${GROUP_ID}${envId}`,
      group: {
        envId,
        name:
          (items[0].envName || "No environment") +
          (items[0].duplicate && items[0].agentId
            ? ` (${items[0].agentId})`
            : ""),
        count: items.length,
        open: !closed.has(envId),
      },
    },
    ...(closed.has(envId) ? [] : items),
  ]);
};

/**
 * Improvements, level 1 — every improvement: one trigger (an Error Feed
 * issue, a schedule, a goal, a manual start) and the search it ran. Run name
 * · Agent type · Status · Runs · Created · Latest run. A row opens level 2,
 * that improvement's runs — chart, compare, choose winner; a run there opens
 * its run page (level 3).
 *
 * With `agent` it's the agent page's Improvements tab: only that agent's.
 * With `env` it's the environment's Improvements tab: every improvement this
 * environment scored, wherever it started (a run, an issue, a goal).
 */
export default function ImprovementSourcesList({ agent, run, env: inEnv }) {
  const runEnvId = run?.envId;
  const runId = run?.runId;
  const navigate = useNavigate();
  const location = useLocation();
  const { state, dispatch } = useSimStore();
  const { agents } = useConnectedAgents();
  const { prs } = useIntegrations();
  const [query, setQuery] = useState("");
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [filters, setFilters] = useState({});
  const [selectedIds, setSelectedIds] = useState([]);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [newOpen, setNewOpen] = useState(false);
  const [verifyOpen, setVerifyOpen] = useState(false);
  /* Back from Connect a new agent (?new=1&agent=agt_…): New improvement
     opens again with that agent picked. The params are dropped once read. */
  const [params, setParams] = useSearchParams();
  const [newAgentId, setNewAgentId] = useState(null);
  useEffect(() => {
    if (run || params.get("new") !== "1") return;
    setNewAgentId(params.get("agent"));
    setNewOpen(true);
    const next = new URLSearchParams(params);
    next.delete("new");
    next.delete("agent");
    setParams(next, { replace: true });
  }, [params]); // eslint-disable-line react-hooks/exhaustive-deps

  /* A running improvement ticks its phase — read the clock while one runs. */
  const [now, setNow] = useState(() => Date.now());
  const improvements = useMemo(
    () => improvementRowsOf({ state, agents, prs, now }),
    [state, agents, prs, now],
  );
  const anyRunning = improvements.some((r) => r.status?.key === "running");
  useEffect(() => {
    if (!anyRunning) return undefined;
    const t = setInterval(() => setNow(Date.now()), 2000);
    return () => clearInterval(t);
  }, [anyRunning]);

  const rows = useMemo(() => {
    /* A run's tab lists what was started from that run — Debug failures,
       a goal's first measure, an issue's reproduce run. */
    const mine = runId
      ? improvements.filter(
          (r) => r.envId === runEnvId && r.fromRunId === runId,
        )
      : inEnv
        ? improvements.filter((r) => r.envId === inEnv.envId)
        : agent
          ? improvements.filter((r) => r.agentKey === agent.key)
          : improvements;
    const envRows = mine.map((r) => {
      const env = (state.myEnvironments || []).find((e) => e.id === r.envId);
      const record = (state.byEnv?.[r.envId]?.optimizations || []).find(
        (o) => o.id === r.recordId,
      );
      const a = agents.find((x) => x.key === r.agentKey);
      /* The run it started from — the run header no longer links here
         (24 Nov review), so the row says it. */
      const envRuns = state.byEnv?.[r.envId]?.runs || [];
      const src = sourceRunOf(
        {
          kind: r.trigger?.kind,
          fromRunId: r.fromRunId,
          createdAt: r.createdAt,
        },
        envRuns,
      );
      const fromRun = src
        ? `From Run ${src.ordinal || envRuns.indexOf(src) + 1}`
        : null;
      return {
        ...r,
        fromRun,
        kind: "env",
        modality: modalityOfSurface(env?.surface),
        /* A running search hasn't settled on its runs yet — "—" until it has. */
        runCount:
          r.status?.key === "running" ? 0 : record?.result?.trials?.length || 0,
        latestAt: record?.completedAt || r.createdAt,
        latestIsRunning: r.status?.key === "running",
        /* The platform's id when it has one — tells same-named environments apart. */
        agentId: a?.values?.agentId || r.agentKey || null,
      };
    });
    const all = envRows;
    /* Two environments with one name: say which agent each is. */
    const counts = new Map();
    all
      .filter((r) => r.kind === "env")
      .forEach((r) => counts.set(r.envId, r.envName));
    const names = new Map();
    [...counts.values()].forEach((n) => names.set(n, (names.get(n) || 0) + 1));
    return all
      .map((r) => ({
        ...r,
        duplicate: r.kind === "env" && names.get(r.envName) > 1,
      }))
      .sort(
        (a, b) =>
          (Date.parse(b.createdAt || 0) || 0) -
          (Date.parse(a.createdAt || 0) || 0),
      );
  }, [
    improvements,
    inEnv,
    agent,
    runEnvId,
    runId,
    agents,
    state.myEnvironments,
    state.byEnv,
  ]);

  const filterFields = useMemo(() => {
    const choicesOf = (pick) =>
      [...new Set(rows.map(pick).filter(Boolean))].sort();
    return [
      {
        value: "agentType",
        label: "Agent type",
        type: "enum",
        choices: choicesOf((r) => r.modality?.label),
      },
      {
        value: "status",
        label: "Status",
        type: "enum",
        choices: choicesOf((r) => r.status?.label),
      },
      {
        value: "trigger",
        label: "Trigger",
        type: "enum",
        choices: choicesOf((r) => r.trigger?.source),
      },
    ];
  }, [rows]);
  const activeFilterCount = Object.values(filters).filter(
    (v) => v?.length,
  ).length;
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return rows.filter((r) => {
      if (
        q &&
        !`${r.name} ${r.envName} ${r.agentName || ""} ${r.trigger?.label || ""} ${r.recordId || ""}`
          .toLowerCase()
          .includes(q)
      )
        return false;
      if (
        filters.agentType?.length &&
        !filters.agentType.includes(r.modality?.label)
      )
        return false;
      if (filters.status?.length && !filters.status.includes(r.status?.label))
        return false;
      if (
        filters.trigger?.length &&
        !filters.trigger.includes(r.trigger?.source)
      )
        return false;
      return true;
    });
  }, [rows, query, filters]);

  /* The Epochs page groups by environment, like the Error Feed groups by
     project. An environment's or agent's tab lists one scope — no groups. */
  const embedded = !!agent || !!run || !!inEnv;
  const grouped = !embedded;
  /* Groups the person folded, by environment id; all open to start. */
  const [closedGroups, setClosedGroups] = useState(() => new Set());
  const toggleGroup = (envId) =>
    setClosedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(envId)) next.delete(envId);
      else next.add(envId);
      return next;
    });
  const listed = useMemo(
    () => (grouped ? withEnvGroups(filtered, closedGroups) : filtered),
    [grouped, filtered, closedGroups],
  );
  const openEnvEpochs = (envId) =>
    navigate(
      envId
        ? `${paths.dashboard.simulate.environmentDetail(envId)}/improvements`
        : paths.dashboard.simulate.environments,
    );

  /* Level 2 comes back here — this page, or the agent's Improvements tab. */
  const back = {
    /* From a run's tab: back to that tab, whatever the URL said. */
    to: runId
      ? `${location.pathname}?tab=improvements`
      : `${location.pathname}${location.search}`,
    label: run
      ? run.label
      : inEnv
        ? inEnv.label
        : agent
          ? agent.name
          : "Epochs",
  };
  /* A group row folds its group; an epoch row opens the epoch. */
  const openRow = (r) =>
    r.group
      ? toggleGroup(r.group.envId)
      : navigate(r.href, { state: { back } });

  const toggleRow = (id) =>
    setSelectedIds((ids) =>
      ids.includes(id) ? ids.filter((x) => x !== id) : [...ids, id],
    );
  const selectedRows = rows.filter((r) => selectedIds.includes(r.id));
  /* A change that has shipped is still followed — the Error Feed watches
     it, the agent's versions name it — so its improvement stays. */
  const keptRows = selectedRows.filter((r) => !!r.output);
  const deletable = selectedRows.filter((r) => !r.output);
  const performDelete = () => {
    const byEnv = {};
    deletable
      .filter((r) => r.kind === "env")
      .forEach((r) => {
        byEnv[r.envId] = [...(byEnv[r.envId] || []), r.recordId];
      });
    Object.entries(byEnv).forEach(([envId, ids]) => {
      const es = state.byEnv?.[envId] || {};
      /* Its unshipped draft and landing records go with it. */
      const without = (map) =>
        Object.fromEntries(
          Object.entries(map || {}).filter(([k]) => !ids.includes(k)),
        );
      dispatch({
        type: "patchEnvState",
        envId,
        patch: {
          optimizations: (es.optimizations || []).filter(
            (o) => !ids.includes(o.id),
          ),
          ...(es.handoffDrafts && { handoffDrafts: without(es.handoffDrafts) }),
          ...(es.handoffLandings && {
            handoffLandings: without(es.handoffLandings),
          }),
        },
      });
    });
    setSelectedIds([]);
    setConfirmDelete(false);
  };

  /* The Agent column earns its place only when the rows name more than one. */
  const manyAgents = new Set(rows.map((r) => r.agentKey)).size > 1;
  /* The environment's own agent — what Run Epoch on its tab starts with. */
  const envAgentId = useMemo(() => {
    if (!inEnv) return null;
    const es = state.byEnv?.[inEnv.envId];
    if (!es?.agent) return null;
    return agentIdOf(envAgentKey(es.agent, inEnv.envId));
  }, [inEnv, state.byEnv]);

  /* Marks an epoch superseded or dismissed on its record; null reopens it. */
  const setClosedAs = (r, value) => {
    const es = state.byEnv?.[r.envId] || {};
    dispatch({
      type: "patchEnvState",
      envId: r.envId,
      patch: {
        optimizations: (es.optimizations || []).map((o) =>
          o.id === r.recordId ? { ...o, closedAs: value } : o,
        ),
      },
    });
  };

  const columns = [
    {
      id: "select",
      header: "",
      size: 44,
      enableSorting: false,
      /* A group row is one cell across the table. */
      colSpan: ({ row }) => (row.group ? columns.length : undefined),
      cell: ({ row }) =>
        row.original.group ? (
          <GroupHeaderLabel
            name={row.original.group.name}
            count={row.original.group.count}
            noun={["epoch", "epochs"]}
            openHint="Open this environment's epochs"
            onOpen={() => openEnvEpochs(row.original.group.envId)}
            open={row.original.group.open}
            onToggle={() => toggleGroup(row.original.group.envId)}
          />
        ) : (
          <Checkbox
            size="small"
            checked={selectedIds.includes(row.original.id)}
            onChange={(e) => {
              e.stopPropagation();
              toggleRow(row.original.id);
            }}
            onClick={(e) => e.stopPropagation()}
            sx={{ p: 0, ...neutralCheckboxSx }}
          />
        ),
    },
    {
      id: "name",
      header: "Name",
      meta: { flex: 1 },
      minSize: 160,
      enableSorting: false,
      cell: ({ row: { original: r } }) => {
        /* Under the name: what started it and where it ran. The agent has
           its own column when more than one is listed. */
        const sub =
          r.kind === "dataset"
            ? `${r.envName} · ${r.sub}`
            : [
                r.duplicate && r.agentId,
                r.fromRun,
                r.trigger && `${r.trigger.source} · ${r.trigger.label}`,
                /* Grouped, the environment is the group row above. */
                !inEnv && !grouped && `in ${r.envName}`,
              ]
                .filter(Boolean)
                .join(" · ");
        return (
          <Box sx={{ minWidth: 0, py: 0.5 }}>
            <Typography
              noWrap
              sx={{ typography: "s2", fontWeight: 600, minWidth: 0 }}
            >
              {r.name}
            </Typography>
            <Typography
              noWrap
              title={sub}
              sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
            >
              {sub}
            </Typography>
          </Box>
        );
      },
    },
    /* The PRD's columns: which agent, how it ended, what it proved, what it
       shipped and what it cost. The runs it tried live on its own page. */
    ...(agent || run || !manyAgents
      ? []
      : [
          {
            id: "agent",
            header: "Agent",
            size: 190,
            enableSorting: false,
            cell: ({ row: { original: r } }) => (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.875}
                sx={{ minWidth: 0 }}
              >
                <Box
                  sx={{
                    width: 22,
                    height: 22,
                    borderRadius: "4px",
                    flexShrink: 0,
                    display: "grid",
                    placeItems: "center",
                    bgcolor: "background.neutral",
                    color: "text.secondary",
                  }}
                >
                  <Iconify icon={r.modality.icon} width={14} />
                </Box>
                <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
                  {r.agentName || r.modality.label}
                </Typography>
              </Stack>
            ),
          },
        ]),
    {
      id: "status",
      header: "Status",
      size: 190,
      enableSorting: false,
      cell: ({ row: { original: r } }) => (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ minWidth: 0 }}
        >
          {/* The PR has its own column: the status keeps only other places. */}
          <StatusPill
            ending={
              r.prLabel && r.status?.detail === r.prLabel
                ? { ...r.status, detail: null }
                : r.status
            }
            headline={r.headline}
          />
          {/* Short, and only where it means something: not where the status
              already says it ("Needs re-check on v10") or the Epoch is done. */}
          {r.stale &&
            !/re-check|shipped|released|resolved/i.test(
              r.status?.label || "",
            ) && (
              <Tooltip
                arrow
                title="The agent moved on after this was measured. It is re-checked on the new version before it can ship."
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "status.warning.fg",
                    flexShrink: 0,
                  }}
                >
                  {r.stale.replace(/^Stale: agent at /, "Stale · ")}
                </Typography>
              </Tooltip>
            )}
        </Stack>
      ),
    },
    {
      id: "version",
      header: "Version",
      size: 120,
      enableSorting: false,
      cell: ({ row: { original: r } }) =>
        r.version ? (
          <Typography
            noWrap
            title={r.version}
            sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
          >
            {r.version}
          </Typography>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.disabled" }}>
            —
          </Typography>
        ),
    },
    {
      id: "pr",
      header: "Pull request",
      size: 90,
      enableSorting: false,
      cell: ({ row: { original: r } }) =>
        r.prLabel ? (
          <Typography noWrap sx={{ typography: "s2" }}>
            {r.prLabel.replace("PR ", "")}
          </Typography>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.disabled" }}>
            —
          </Typography>
        ),
    },
    {
      id: "result",
      header: "Result",
      size: 300,
      enableSorting: false,
      cell: ({ row: { original: r } }) =>
        r.held ? (
          /* One line: what it fixed, then what it broke (red when it broke any). */
          <Typography
            noWrap
            sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
          >
            {r.held.text}
            {(r.held.broke != null || r.held.note) && (
              <Box
                component="span"
                sx={{
                  color: r.held.broke ? "status.danger.fg" : "text.secondary",
                }}
              >
                {" · "}
                {r.held.broke == null
                  ? r.held.note
                  : r.held.broke
                    ? `broke ${r.held.broke}`
                    : "broke none"}
              </Box>
            )}
          </Typography>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.disabled" }}>
            —
          </Typography>
        ),
    },
    {
      id: "cost",
      header: "Cost",
      size: 110,
      enableSorting: false,
      cell: ({ row: { original: r } }) =>
        r.credits != null ? (
          <Typography
            noWrap
            sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
          >{`${r.credits.toLocaleString()} credits`}</Typography>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.disabled" }}>
            —
          </Typography>
        ),
    },
    {
      id: "createdAt",
      header: "Created",
      size: 140,
      enableSorting: false,
      cell: ({ row: { original: r } }) => (
        <Typography noWrap sx={{ typography: "s3", color: "text.subtitle" }}>
          {formatCreatedAt(r.createdAt)}
        </Typography>
      ),
    },
    {
      id: "actions",
      header: "",
      size: 48,
      enableSorting: false,
      cell: ({ row: { original: r } }) => {
        /* Only an epoch that hasn't started shipping can be closed out by hand. */
        const open = r.status?.key !== "running" && !r.output;
        const items = open
          ? r.closedAs
            ? [
                {
                  label: "Reopen",
                  hint: "Back to its own status.",
                  icon: "solar:restart-linear",
                  onClick: () => setClosedAs(r, null),
                },
              ]
            : [
                {
                  label: "Mark superseded",
                  hint: "A newer epoch or edit replaced it.",
                  icon: "solar:copy-linear",
                  onClick: () => setClosedAs(r, "superseded"),
                },
                {
                  label: "Dismiss",
                  hint: "Not going to ship it.",
                  icon: "solar:close-circle-linear",
                  onClick: () => setClosedAs(r, "dismissed"),
                },
              ]
          : [];
        return items.length ? (
          <Box onClick={(e) => e.stopPropagation()}>
            <EpochMoreMenu items={items} />
          </Box>
        ) : null;
      },
    },
  ];

  return (
    <Box
      sx={
        embedded
          ? { display: "flex", flexDirection: "column", gap: 2 }
          : {
              height: "100%",
              display: "flex",
              flexDirection: "column",
              gap: 2,
              overflow: "hidden",
              minHeight: 0,
              p: 2,
            }
      }
    >
      {!embedded && (
        <PageHeader
          sx={{ mb: 0, flexShrink: 0 }}
          title="Epochs"
          description="Every epoch across your environments."
        />
      )}

      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ flexShrink: 0 }}
      >
        <TextField
          size="small"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={
            inEnv
              ? "Search by name or issue"
              : "Search by name, environment or issue"
          }
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifer-linear"
                  width={16}
                  sx={{ color: "text.subtitle" }}
                />
              </InputAdornment>
            ),
          }}
          sx={{ width: 300, ...compactInputSx }}
        />
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:filter-linear" width={16} />}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
          onClick={(e) => setFilterAnchorEl(e.currentTarget)}
          sx={{
            /* Selected reads neutral, never purple — purple is for actions. */
            borderColor: activeFilterCount ? "text.primary" : "divider",
            color: activeFilterCount ? "text.primary" : "text.secondary",
            bgcolor: activeFilterCount ? "action.selected" : "transparent",
            "&:hover": {
              borderColor: activeFilterCount ? "text.primary" : "text.disabled",
              bgcolor: activeFilterCount ? "action.selected" : "action.hover",
            },
          }}
        >
          {`Filter${activeFilterCount ? ` (${activeFilterCount})` : ""}`}
        </Button>
        <Box flex={1} />
        {/* RSI PRD Flow 4 — start one aimed at a goal. A run's Debug failures
            stays the other way in. The agent's tab has its own header; the
            environment's tab starts one with its agent (secondary — the
            environment's primary is Run simulation). */}
        {inEnv && !run && (
          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:play-linear" width={16} />}
            onClick={() => {
              setNewAgentId(envAgentId);
              setNewOpen(true);
            }}
            sx={{ color: "text.primary", borderColor: "divider" }}
          >
            Run Epoch
          </Button>
        )}
        {/* Flow D: check a change you made — yourself or with your coding
            agent — against a baseline. Charged like a run. */}
        {inEnv && !run && (
          <>
            <Button
              size="small"
              variant="outlined"
              startIcon={
                <Iconify icon="solar:check-circle-linear" width={16} />
              }
              onClick={() => setVerifyOpen(true)}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Verify a change
            </Button>
            <VerifyChangeDrawer
              open={verifyOpen}
              onClose={() => setVerifyOpen(false)}
              envId={inEnv.envId}
            />
          </>
        )}
        {!embedded && (
          <Button
            size="small"
            variant="contained"
            color="primary"
            startIcon={<Iconify icon="solar:add-linear" width={16} />}
            onClick={() => setNewOpen(true)}
          >
            New epoch
          </Button>
        )}
        {/* The agent's own tab: start one with this agent already picked.
            An archived, deleted or disconnected agent can't start one. */}
        {agent && !run && !inEnv && (
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={["archived", "deleted", "disconnected"].includes(
              agentStatusOf(agent).status,
            )}
            startIcon={<Iconify icon="solar:add-linear" width={16} />}
            onClick={() => {
              setNewAgentId(agentIdOf(agent.key));
              setNewOpen(true);
            }}
          >
            New epoch
          </Button>
        )}
        <NewImprovement
          open={newOpen}
          initialAgentId={newAgentId}
          onClose={() => {
            setNewOpen(false);
            setNewAgentId(null);
          }}
        />
      </Stack>

      {/* Acceptance rate, time to proposal, fix survival — over what's listed. */}
      {!run && !inEnv && <ImprovementMetricsStrip rows={rows} />}

      <ObjectFilterPanel
        anchorEl={filterAnchorEl}
        open={Boolean(filterAnchorEl)}
        onClose={() => setFilterAnchorEl(null)}
        filterFields={filterFields}
        currentFilters={filters}
        onApply={(f) => {
          setFilters(f || {});
          setFilterAnchorEl(null);
        }}
        placement="bottom-start"
      />

      {selectedIds.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            flexShrink: 0,
            px: 2,
            py: 1,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Typography sx={{ typography: "s2" }}>
            <Box component="span" sx={{ fontWeight: 600 }}>
              {selectedIds.length}
            </Box>
            <Box component="span" sx={{ color: "text.secondary" }}>
              {selectedIds.length === 1
                ? " epoch selected"
                : " epochs selected"}
            </Box>
          </Typography>
          <Box flex={1} />
          <Button
            variant="outlined"
            size="small"
            onClick={() => setSelectedIds([])}
            sx={{ minWidth: 0 }}
          >
            Clear
          </Button>
          <Button
            variant="outlined"
            size="small"
            onClick={() => setConfirmDelete(true)}
            startIcon={
              <Iconify icon="solar:trash-bin-trash-linear" width={14} />
            }
            sx={{
              color: "status.danger.fg",
              minWidth: 0,
              "&:hover": { bgcolor: "status.danger.bg" },
            }}
          >
            Delete
          </Button>
        </Stack>
      )}

      <Box
        sx={
          embedded
            ? /* On the agent page it runs to the bottom of the screen, like the page's own list. */
              {
                display: "flex",
                overflow: "hidden",
                height: selectedIds.length
                  ? "calc(100vh - 266px)"
                  : "calc(100vh - 202px)",
                minHeight: HEADER_HEIGHT + 3 * ROW_HEIGHT,
              }
            : {
                flex: 1,
                minHeight: 0,
                display: "flex",
                /* Group rows aren't rows you open: no hover, no pointer. */
                [`& .MuiDataGrid-row[data-id^="${GROUP_ID}"]`]: {
                  "&:hover": { bgcolor: "transparent" },
                  "& .MuiDataGrid-cell": { cursor: "default" },
                },
              }
        }
      >
        <DataTable
          columns={columns}
          data={listed}
          rowCount={listed.length}
          getRowId={(r) => r.id}
          onRowClick={openRow}
          rowHeight={ROW_HEIGHT}
          headerHeight={HEADER_HEIGHT}
          emptyMessage={
            query || activeFilterCount
              ? "Nothing matches."
              : run
                ? `Nothing has been improved from ${run.label} yet. Debug failures starts one from its failing scenarios.`
                : inEnv
                  ? "No epochs here yet. Run Epoch starts one with this environment's agent; Debug failures on a finished run and Run Epoch on an Error Feed issue start one too."
                  : agent
                    ? `No epochs for ${agent.name} yet. Start one with New epoch, from Debug failures on a finished run, or with Run Epoch on an Error Feed issue.`
                    : "No epochs yet. Start one with New epoch."
          }
        />
      </Box>

      <ClosableDialog
        open={confirmDelete}
        onClose={() => setConfirmDelete(false)}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 400 } }}
        fullWidth
      >
        <DialogTitle sx={{ typography: "m2", fontWeight: 600 }}>
          {!deletable.length
            ? keptRows.length === 1
              ? `${keptRows[0].name} can't be deleted`
              : "These epochs can't be deleted"
            : deletable.length === 1
              ? `Delete ${deletable[0].name}?`
              : `Delete ${deletable.length} epochs?`}
        </DialogTitle>
        <DialogContent>
          {deletable.length > 0 && (
            <DialogContentText sx={{ typography: "s2" }}>
              {
                "Their candidates, results and unreleased drafts go with them. The environments and their own runs stay as they are."
              }
            </DialogContentText>
          )}
          {keptRows.length > 0 && (
            <DialogContentText
              sx={{ typography: "s2", mt: deletable.length ? 1.5 : 0 }}
            >
              {`${keptRows.length === 1 ? `${keptRows[0].name} stays` : `${keptRows.length} stay`} — ${keptRows.map((r) => r.output.label).join(", ")}. A shipped change is still followed: the Error Feed watches it and the agent's versions point back to the epoch that made it.`}
            </DialogContentText>
          )}
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button
            onClick={() => setConfirmDelete(false)}
            sx={{ color: "text.secondary" }}
          >
            {deletable.length ? "Cancel" : "Close"}
          </Button>
          {deletable.length > 0 && (
            <Button variant="contained" onClick={performDelete} color="error">
              {keptRows.length ? `Delete ${deletable.length}` : "Delete"}
            </Button>
          )}
        </DialogActions>
      </ClosableDialog>
    </Box>
  );
}

ImprovementSourcesList.propTypes = {
  agent: PropTypes.object,
  run: PropTypes.shape({
    envId: PropTypes.string,
    runId: PropTypes.string,
    label: PropTypes.string,
  }),
  env: PropTypes.shape({
    envId: PropTypes.string,
    label: PropTypes.string,
  }),
};
