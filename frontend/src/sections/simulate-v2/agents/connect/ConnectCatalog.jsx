import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  InputBase,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { LogoTile } from "../../environments/LandingBits";
import { PANEL_SX, focusRing } from "../../environments/landingStyles";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { highlightOf, searchCatalog } from "./catalogSearch";
import WhichClientDrawer from "../../components/WhichClientDrawer";

/**
 * Every way to connect an agent, as one searchable list.
 *
 * The box searches the ways in only — type a name (GitHub, Vapi,
 * LangGraph, endpoint…) and the list narrows. Chips narrow by where the
 * agent lives. Nothing is folded behind
 * "N more" — the whole list scrolls, and every row says what it is and the
 * step it starts, with Connect beside it; how a fix comes back is said once
 * per group.
 */
/* Dense catalogue: how many of a long part show before Show all. */
const DENSE_LIMIT = 6;

export default function ConnectCatalog({
  groups,
  pickedId,
  onPick,
  emptyHint,
  onFallback,
  compact = false,
  dense = false,
  showAll = true,
  ready = {},
  onBuild = null,
}) {
  const [query, setQuery] = useState("");
  /* Dense: long parts show their first few until opened. */
  const [opened, setOpened] = useState({});
  const [clientGuide, setClientGuide] = useState(false);
  /* Without an All chip, it opens on the first group. */
  const [filter, setFilter] = useState(showAll ? "all" : groups[0]?.id);
  const inputRef = useRef(null);

  const items = useMemo(
    () => groups.flatMap((g) => g.items.map((it) => ({ ...it, group: g }))),
    [groups],
  );
  const total = items.length;
  const searching = !!query.trim();
  /* Forgiving: case, spaces and punctuation don't matter, and keywords count
     (LangChain finds LangGraph) — best matches first (catalogSearch). */
  const matches = useMemo(
    () => (searching ? searchCatalog(items, query) : []),
    [items, query, searching],
  );
  /* Results stay under the group they belong to, in the tabs' order. */
  const resultGroups = useMemo(
    () =>
      groups
        .map((g) => ({
          ...g,
          id: `results-${g.id}`,
          title: g.title,
          count: 0,
          items: matches.filter((it) => it.group.id === g.id),
        }))
        .filter((g) => g.items.length),
    [groups, matches],
  );
  /* The order arrow keys walk: the results as shown. */
  const ordered = useMemo(
    () => resultGroups.flatMap((g) => g.items),
    [resultGroups],
  );
  const [active, setActive] = useState(0);
  useEffect(() => {
    setActive(0);
  }, [query]);
  /* "/" anywhere on the page jumps to the box. */
  useEffect(() => {
    const onSlash = (e) => {
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) return;
      const el = document.activeElement;
      if (
        el &&
        (el.tagName === "INPUT" ||
          el.tagName === "TEXTAREA" ||
          el.isContentEditable)
      )
        return;
      e.preventDefault();
      inputRef.current?.focus();
    };
    window.addEventListener("keydown", onSlash);
    return () => window.removeEventListener("keydown", onSlash);
  }, []);

  /* What the list shows: search results by group; or one chip's items; or every group. */
  const sections = useMemo(() => {
    if (searching) return resultGroups;
    if (filter !== "all")
      return groups
        .filter((g) => g.id === filter)
        .map((g) => ({
          ...g,
          items: g.items.map((it) => ({ ...it, group: g })),
        }));
    /* All is every group, each way in listed once. */
    return groups.map((g) => ({
      ...g,
      items: g.items.map((it) => ({ ...it, group: g })),
    }));
  }, [searching, resultGroups, filter, groups]);

  const onKey = (e) => {
    if (e.key === "Escape") {
      setQuery("");
      return;
    }
    /* Up and down walk the results; Enter connects the one marked. */
    if (
      searching &&
      ordered.length &&
      (e.key === "ArrowDown" || e.key === "ArrowUp")
    ) {
      e.preventDefault();
      setActive((i) =>
        e.key === "ArrowDown"
          ? Math.min(i + 1, ordered.length - 1)
          : Math.max(i - 1, 0),
      );
      return;
    }
    if (e.key === "Enter" && ordered[active]) onPick(ordered[active]);
  };

  return (
    <Stack spacing={1.5}>
      {/* ── the one box ── */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 1.5,
          height: 44,
          border: "1px solid",
          borderRadius: 1,
          borderColor: "divider",
          bgcolor: "background.paper",
          transition: "border-color .12s ease",
          "&:focus-within": {
            borderColor: (t) => alpha(t.palette.text.primary, 0.45),
          },
        }}
      >
        <Iconify
          icon="solar:magnifer-linear"
          width={16}
          sx={{ color: "text.disabled", flexShrink: 0 }}
        />
        <InputBase
          inputRef={inputRef}
          fullWidth
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={onKey}
          placeholder="Search ways to connect — GitHub, Vapi, LangGraph, endpoint…"
          endAdornment={
            !query ? (
              <Box
                component="kbd"
                sx={{
                  px: 0.75,
                  py: 0.125,
                  mr: 0.5,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  typography: "s3",
                  color: "text.disabled",
                  fontFamily: "inherit",
                }}
              >
                /
              </Box>
            ) : null
          }
          inputProps={{
            "aria-label": "Search ways to connect",
            spellCheck: false,
          }}
          sx={{
            typography: "s1",
            "& input::placeholder": { color: "text.disabled", opacity: 1 },
          }}
        />
        {query && (
          <ButtonBase
            onClick={() => {
              setQuery("");
              inputRef.current?.focus();
            }}
            aria-label="Clear"
            sx={{
              borderRadius: "4px",
              p: 0.25,
              color: "text.disabled",
              "&:hover": { color: "text.primary" },
              "&.Mui-focusVisible": focusRing,
            }}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </ButtonBase>
        )}
      </Box>

      {/* ── the chips ── */}
      {!searching && (
        <Stack spacing={0.75}>
          <Stack
            direction={{ xs: "column", md: "row" }}
            alignItems={{ md: "center" }}
            spacing={{ xs: 1, md: 2 }}
          >
            {/* Which list you see: the design system's segmented control,
                not chips — so it can't be mistaken for a tag or a button. */}
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <SegmentedTabs
                value={filter}
                onChange={(_, v) => setFilter(v)}
                variant="scrollable"
                scrollButtons={false}
              >
                {showAll && (
                  <Tab value="all" label={<Count label="All" n={total} />} />
                )}
                {groups.map((g) => (
                  <Tab
                    key={g.id}
                    value={g.id}
                    label={<Count label={g.title} n={g.items.length} />}
                  />
                ))}
              </SegmentedTabs>
            </Box>
            {/* Nothing to connect: the agent can start here instead. */}
            {onBuild && (
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                {"No agent yet? "}
                <ButtonBase
                  onClick={onBuild}
                  sx={{
                    typography: "s2",
                    fontWeight: 600,
                    color: "text.primary",
                    verticalAlign: "baseline",
                    borderRadius: "4px",
                    "&:hover": { textDecoration: "underline" },
                    "&.Mui-focusVisible": focusRing,
                  }}
                >
                  Build one in Future AGI
                </ButtonBase>
                {" — write its prompt, pick a model, add tools."}
              </Typography>
            )}
          </Stack>
        </Stack>
      )}

      {/* ── the list: one panel per part, each with its own header ── */}
      {searching && !matches.length ? (
        <Box sx={{ ...PANEL_SX, overflow: "hidden" }}>
          <Stack
            alignItems="center"
            spacing={1}
            sx={{ py: 5, px: 2, textAlign: "center" }}
          >
            <Typography
              sx={{ typography: "s1", fontWeight: 600 }}
            >{`Nothing matches “${query.trim()}”`}</Typography>
            {emptyHint && (
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {emptyHint}
              </Typography>
            )}
            {onFallback && (
              <Button
                size="small"
                variant="outlined"
                onClick={onFallback}
                sx={{ color: "text.primary", borderColor: "divider", mt: 0.5 }}
              >
                Connect an agent endpoint
              </Button>
            )}
          </Stack>
        </Box>
      ) : (
        sections.map((sec) => {
          const parted = sec.sections && !searching;
          const grid = (rows, columns, rowProps = () => ({})) => (
            <Box
              sx={(t) => ({
                display: "grid",
                gridTemplateColumns: "1fr",
                px: 1,
                py: dense ? 0.5 : 1,
                [t.breakpoints.up(compact ? "lg" : "md")]: {
                  gridTemplateColumns: `repeat(${dense ? 3 : columns || 2}, 1fr)`,
                  columnGap: dense ? 1 : 4,
                },
              })}
            >
              {rows.map((it) => (
                <CatalogRow
                  key={`${sec.id}-${it.id}`}
                  item={it}
                  ready={ready[it.id]}
                  selected={pickedId === it.id}
                  onPick={onPick}
                  dense={dense}
                  {...rowProps(it)}
                  {...(dense && !ready[it.id] && { single: true })}
                />
              ))}
            </Box>
          );
          /* The tab names the group, and each panel says how it comes back —
           nothing sits between the tabs and the panels. A group in parts
           (Code: a repository, our SDK, or neither) is a panel per part. */
          if (parted) {
            return (
              <Stack key={sec.id} spacing={1.25}>
                {Object.entries(sec.sections).map(([key, part]) => {
                  const rows = sec.items.filter((it) => it.section === key);
                  if (!rows.length) return null;
                  const cut =
                    dense && rows.length > DENSE_LIMIT && !opened[key];
                  const shown = cut ? rows.slice(0, DENSE_LIMIT) : rows;
                  return (
                    <PartPanel
                      key={key}
                      title={part.title}
                      reach={part.reach}
                      action={
                        key === "sdk" ? (
                          <Button
                            size="small"
                            variant="text"
                            onClick={() => setClientGuide(true)}
                            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                          >
                            Which client to use?
                          </Button>
                        ) : null
                      }
                    >
                      {part.dropzone ? (
                        <DropZone item={rows[0]} onPick={onPick} />
                      ) : (
                        <>
                          {grid(shown, part.columns, (it) => ({
                            sub: it.short,
                            single: !!it.short && !ready[it.id],
                          }))}
                          {dense && rows.length > DENSE_LIMIT && (
                            <ButtonBase
                              onClick={() =>
                                setOpened((o) => ({ ...o, [key]: !o[key] }))
                              }
                              sx={{
                                mx: 2,
                                mb: 1,
                                typography: "s3",
                                fontWeight: 500,
                                color: "text.secondary",
                                "&:hover": { color: "text.primary" },
                                "&.Mui-focusVisible": focusRing,
                              }}
                            >
                              {cut ? `Show all ${rows.length}` : "Show fewer"}
                            </ButtonBase>
                          )}
                        </>
                      )}
                    </PartPanel>
                  );
                })}
              </Stack>
            );
          }
          const rows = grid(sec.items, 2, (it) => ({
            active: searching && ordered[active]?.id === it.id,
            query: searching ? query : "",
          }));
          /* Searching spans the groups, so each result group is named. */
          if (searching) {
            return (
              <PartPanel
                key={sec.id}
                heading
                reach={sec.reach}
                title={
                  <>
                    {sec.title}
                    <Box
                      component="span"
                      sx={{
                        fontWeight: 400,
                        color: "text.secondary",
                        ml: 0.75,
                      }}
                    >
                      {sec.items.length}
                    </Box>
                  </>
                }
              >
                {rows}
              </PartPanel>
            );
          }
          return (
            <Box key={sec.id} sx={{ ...PANEL_SX, overflow: "hidden" }}>
              {rows}
            </Box>
          );
        })
      )}
      <WhichClientDrawer
        open={clientGuide}
        onClose={() => setClientGuide(false)}
      />
    </Stack>
  );
}

ConnectCatalog.propTypes = {
  /* Rows whose account is already connected, by row id: { line } — said on the row (connectedAccounts.js). */
  ready: PropTypes.object,
  /* Opens Build in Future AGI — for someone with no agent to connect. */
  onBuild: PropTypes.func,
  groups: PropTypes.array.isRequired,
  pickedId: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  emptyHint: PropTypes.node,
  /* Offered when a search finds nothing. */
  onFallback: PropTypes.func,
  /* Inside a drawer: two columns only on wide screens. */
  compact: PropTypes.bool,
  /* Name-only rows in three columns, long parts cut to their first few. */
  dense: PropTypes.bool,
  /* An All chip listing every group at once — off where the list shares a drawer with other ways in. */
  showAll: PropTypes.bool,
};

function Count({ label, n }) {
  return (
    <>
      {label}
      <Box
        component="span"
        sx={{
          ml: 0.5,
          fontWeight: 400,
          color: "text.secondary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {n}
      </Box>
    </>
  );
}
Count.propTypes = { label: PropTypes.string, n: PropTypes.number };

/* One part of the list: its name and what it needs in a header row, then its rows. */
function PartPanel({ title, reach, heading = false, action = null, children }) {
  return (
    <Box sx={{ ...PANEL_SX, overflow: "hidden" }}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "baseline" }}
        spacing={{ xs: 0.25, sm: 1.25 }}
        sx={{ px: 2, py: 1, borderBottom: "1px solid", borderColor: "divider" }}
      >
        <Typography
          component={heading ? "h3" : "h4"}
          sx={{ typography: "s1", fontWeight: 600, flexShrink: 0 }}
        >
          {title}
        </Typography>
        {reach && (
          <Typography
            sx={{
              typography: heading ? "s2" : "s3",
              color: "text.secondary",
              minWidth: 0,
            }}
          >
            {reach}
          </Typography>
        )}
        {action && (
          <Box sx={{ ml: { sm: "auto !important" }, alignSelf: { sm: "center" } }}>
            {action}
          </Box>
        )}
      </Stack>
      {children}
    </Box>
  );
}
PartPanel.propTypes = {
  title: PropTypes.node,
  reach: PropTypes.string,
  heading: PropTypes.bool,
  /* Shown at the header's right, e.g. "Which client to use?" on Through our SDK. */
  action: PropTypes.node,
  children: PropTypes.node,
};

/*
  Upload, as what it is: a place to drop a folder or a .zip. Dropping (or
  Upload) opens the upload setup with the files already in it.
*/
function DropZone({ item, onPick }) {
  const [over, setOver] = useState(false);
  const inputRef = useRef(null);
  const take = (list) =>
    onPick({
      ...item,
      initial: {
        ...(item.initial || {}),
        files: Array.from(list || []).map((f) => ({
          name: f.name,
          size: f.size,
        })),
      },
    });
  return (
    <Box
      onDragOver={(e) => {
        e.preventDefault();
        setOver(true);
      }}
      onDragLeave={() => setOver(false)}
      onDrop={(e) => {
        e.preventDefault();
        setOver(false);
        if (e.dataTransfer?.files?.length) take(e.dataTransfer.files);
      }}
      sx={{
        /* A dashed drop area inside the panel; dragging over it tints. */
        m: 1.25,
        px: 1.75,
        py: 1.25,
        display: "flex",
        alignItems: "center",
        gap: 1.5,
        border: "1px dashed",
        borderColor: over ? "text.primary" : "divider",
        borderRadius: 1,
        bgcolor: (t) =>
          over ? alpha(t.palette.text.primary, 0.05) : "transparent",
        transition: "background-color .12s ease, border-color .12s ease",
      }}
    >
      <LogoTile icon={item.icon} />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s2_1", fontWeight: 500 }}>
          {over ? "Drop to upload" : "Choose a folder or drag & drop it here"}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          Up to 200 MB · secrets and dependencies are left out
        </Typography>
      </Box>
      <input
        ref={inputRef}
        type="file"
        hidden
        multiple
        accept=".zip,.tar,.gz,.tgz,.py,.ts,.js,.json,.yaml,.yml,.md"
        onChange={(e) => {
          if (e.target.files?.length) take(e.target.files);
          e.target.value = "";
        }}
      />
      <Button
        size="small"
        variant="outlined"
        onClick={() => inputRef.current?.click()}
        sx={{
          color: "text.primary",
          borderColor: "divider",
          flexShrink: 0,
          "&:hover": { borderColor: "text.primary", bgcolor: "transparent" },
        }}
      >
        Browse folder
      </Button>
    </Box>
  );
}
DropZone.propTypes = {
  item: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
};

/* One way in: what it is, the step it starts, and Connect. */
function CatalogRow({
  item,
  selected,
  onPick,
  showGroup,
  sub,
  single = false,
  dense = false,
  ready = null,
  active = false,
  query = "",
}) {
  const rowRef = useRef(null);
  /* The row the arrow keys are on stays in view. */
  useEffect(() => {
    if (active) rowRef.current?.scrollIntoView({ block: "nearest" });
  }, [active]);
  const hit = highlightOf(item.name, query);
  return (
    <ButtonBase
      ref={rowRef}
      onClick={() => onPick(item)}
      aria-pressed={selected}
      data-active={active || undefined}
      sx={{
        width: "100%",
        justifyContent: "flex-start",
        textAlign: "left",
        gap: 1.25,
        px: 1,
        py: dense ? 0.375 : single ? 0.5 : 0.75,
        borderRadius: 1,
        bgcolor: selected ? "action.selected" : "transparent",
        transition: "background-color .12s ease",
        "&:hover": {
          bgcolor: (t) =>
            alpha(t.palette.text.primary, selected ? 0.09 : 0.045),
        },
        "&:hover .cat-connect, &.Mui-focusVisible .cat-connect, &[data-active] .cat-connect":
          { borderColor: "text.primary", opacity: 1 },
        "&[data-active]": {
          bgcolor: (t) => alpha(t.palette.text.primary, 0.06),
        },
        "&.Mui-focusVisible": focusRing,
        "&.Mui-disabled": { opacity: 0.55 },
      }}
    >
      <LogoTile logo={item.logo} icon={item.icon} />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          noWrap
          sx={{
            typography: "s2_1",
            fontWeight: 500,
            color: "text.primary",
          }}
        >
          {hit ? (
            <>
              {item.name.slice(0, hit[0])}
              <Box
                component="mark"
                sx={{
                  bgcolor: (t) => alpha(t.palette.text.primary, 0.14),
                  color: "inherit",
                  borderRadius: "4px",
                }}
              >
                {item.name.slice(hit[0], hit[1])}
              </Box>
              {item.name.slice(hit[1])}
            </>
          ) : (
            item.name
          )}
        </Typography>
        {!single && (
          <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
            {ready ? (
              /* Its account is connected already: say what's waiting there. */
              <>
                <Box
                  component="span"
                  sx={{
                    display: "inline-block",
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "status.success.solid",
                    mr: 0.75,
                    verticalAlign: "middle",
                  }}
                />
                {ready.line}
              </>
            ) : (
              sub ||
              [
                item.untested && "Untested",
                showGroup && item.group?.title,
                item.next || item.need,
              ]
                .filter(Boolean)
                .join(" · ")
            )}
          </Typography>
        )}
      </Box>
      {/* Looks like a button; the whole row is the click. */}
      <Box
        className="cat-connect"
        sx={{
          flexShrink: 0,
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          px: 1.25,
          height: dense ? 24 : 28,
          borderRadius: "4px",
          border: "1px solid",
          borderColor: "divider",
          /* Dense: the row is the click; Connect shows on hover or focus. */
          ...(dense && !selected && { opacity: 0 }),
          typography: "s3",
          fontWeight: 600,
          color: "text.primary",
          transition: "border-color .12s ease",
        }}
      >
        {selected && <Iconify icon="solar:check-circle-linear" width={14} />}
        {/* The verb says what happens next: code is uploaded, the rest connected. */}
        {selected
          ? "Selected"
          : ready?.action || (item.kind === "upload" ? "Upload" : "Connect")}
      </Box>
    </ButtonBase>
  );
}
CatalogRow.propTypes = {
  item: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
  showGroup: PropTypes.bool,
  /* In place of the next step — where the part's heading already says it. */
  sub: PropTypes.string,
  /* Name only — a framework under "Through our SDK" needs no second line. */
  single: PropTypes.bool,
  /* One line, tighter, Connect on hover — for the build drawer. */
  dense: PropTypes.bool,
  /* Its account is connected: { line } replaces the next step. */
  ready: PropTypes.object,
  /* The row the arrow keys are on, while searching. */
  active: PropTypes.bool,
  /* The search, to mark in the name. */
  query: PropTypes.string,
};
