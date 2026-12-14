import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useDeferredValue, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Fade,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SectionCard from "../../components/SectionCard";
import MockBadge from "../../components/MockBadge";
import StartingDataJson from "./StartingDataJson";
import StartingDataGrid from "./StartingDataGrid";
import {
  ENV_SHAPE,
  OVERVIEW_COPY,
  startingCollections,
  worldTables,
} from "./overview.constants";
import { MoreToggle } from "./OverviewPrimitives";

const MONO = "ui-monospace, Menlo, monospace";

// The seeded rows that fill the world before the agent arrives — rebuilt every
// task, so nothing carries over.

function RowCount({ rows }) {
  const count = Number(rows) || 0;
  return (
    // A span: the count also sits inside the starting-data row buttons.
    <Typography
      component="span"
      sx={{
        typography: "s2",
        fontWeight: count ? 600 : 400,
        color: count ? "text.primary" : "text.tertiary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {count ? count.toLocaleString() : OVERVIEW_COPY.emptyTable}
    </Typography>
  );
}

RowCount.propTypes = {
  rows: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
};

export function SeededDataCard({ env }) {
  const tables = worldTables(env);
  // A table the API sent without a row count adds nothing and shows no count.
  const hasRows = (t) => Number.isFinite(t.rows);
  const totalRows = tables.filter(hasRows).reduce((a, t) => a + t.rows, 0);
  if (!tables.length) return null;
  return (
    <SectionCard
      dense
      title={OVERVIEW_COPY.seededTitle}
      subtitle={OVERVIEW_COPY.seedBlurb(totalRows)}
      action={env.provenance?.seedTables === "mock" ? <MockBadge /> : null}
    >
      <Stack
        divider={
          <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
        }
      >
        {tables.map((t) => (
          <Stack
            key={t.name}
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{ px: 2.5, py: 1 }}
          >
            <Iconify
              icon="solar:database-linear"
              width={16}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Box flex={1} minWidth={0}>
              <Typography
                sx={{ typography: "s2", fontWeight: 500, fontFamily: MONO }}
              >
                {t.name}
              </Typography>
              {t.note && (
                <OverflowTooltip title={t.note}>
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {t.note}
                  </Typography>
                </OverflowTooltip>
              )}
            </Box>
            {hasRows(t) && <RowCount rows={t.rows} />}
          </Stack>
        ))}
      </Stack>
    </SectionCard>
  );
}
SeededDataCard.propTypes = { env: ENV_SHAPE.isRequired };

const USED_BY_SHOWN = 6;

function UsedBy({ names }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const list = Array.isArray(names) ? names : [names];
  const shown = list.slice(0, USED_BY_SHOWN);
  const rest = list.slice(USED_BY_SHOWN);
  return (
    <>
      {OVERVIEW_COPY.usedBy(shown)}
      {rest.length > 0 && (
        <>
          <Fade in={open} timeout={reduceMotion ? 0 : undefined} unmountOnExit>
            <Box component="span">{`, ${rest.join(", ")}`}</Box>
          </Fade>
          <MoreToggle
            open={open}
            count={rest.length}
            onToggle={() => setOpen((was) => !was)}
            sx={{ ml: 0.5 }}
          />
        </>
      )}
    </>
  );
}

UsedBy.propTypes = {
  names: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.arrayOf(PropTypes.string),
  ]).isRequired,
};

const DEPENDENCY_SHAPE = PropTypes.arrayOf(
  PropTypes.shape({
    name: PropTypes.string,
    kind: PropTypes.string,
    provides: PropTypes.string,
    usedBy: PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.arrayOf(PropTypes.string),
    ]),
  }),
);

export function DependsOnCard({ dependsOn, runtimeDependsOn }) {
  const groups = [
    { id: "built", label: OVERVIEW_COPY.dependsBuilt, rows: dependsOn || [] },
    {
      id: "runtime",
      label: OVERVIEW_COPY.dependsRuntime,
      rows: runtimeDependsOn || [],
    },
  ].filter((group) => group.rows.length);
  const split = groups.length > 1;
  if (!groups.length) return null;
  return (
    <SectionCard
      dense
      title={OVERVIEW_COPY.dependsTitle}
      subtitle={split ? OVERVIEW_COPY.dependsSubtitle : groups[0].label}
    >
      {groups.map((group, index) => (
        <Box
          key={group.id}
          role="group"
          aria-label={group.label}
          sx={{
            borderTop: index ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          {split && (
            <Typography
              sx={{
                px: 2.5,
                py: 0.75,
                typography: "s3",
                fontWeight: 500,
                color: "text.tertiary",
                bgcolor: "background.neutral",
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              {group.label}
            </Typography>
          )}
          <DependencyRows rows={group.rows} />
        </Box>
      ))}
    </SectionCard>
  );
}
DependsOnCard.propTypes = {
  dependsOn: DEPENDENCY_SHAPE,
  runtimeDependsOn: DEPENDENCY_SHAPE,
};

function DependencyRows({ rows }) {
  return (
    <Stack
      divider={
        <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
      }
    >
      {rows.map((d) => (
        <Box key={d.name} sx={{ px: 2.5, py: 1 }}>
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography
              sx={{ typography: "s2", fontWeight: 500, fontFamily: MONO }}
            >
              {d.name}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {d.kind}
            </Typography>
          </Stack>
          <Typography
            sx={{ typography: "s2", color: "text.secondary", mt: 0.25 }}
          >
            {d.provides}
          </Typography>
          {d.usedBy?.length > 0 && (
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                mt: 0.5,
                fontFamily: MONO,
                overflowWrap: "anywhere",
              }}
            >
              <UsedBy names={d.usedBy} />
            </Typography>
          )}
        </Box>
      ))}
    </Stack>
  );
}
DependencyRows.propTypes = { rows: DEPENDENCY_SHAPE };

export function StartingDataCard({
  baseEnvironment,
  tableColumns,
  title = OVERVIEW_COPY.seededTitle,
}) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const timeout = reduceMotion ? 0 : "auto";
  const [view, setView] = useState("grid");
  const [openTable, setOpenTable] = useState(null);
  const [showCode, setShowCode] = useState(false);
  const collections = startingCollections(baseEnvironment);
  const totalRows = collections.reduce(
    (total, c) => total + (Number(c.rows) || 0),
    0,
  );
  const hasGrid = collections.length > 0;
  // The toggle flips at once; the heavier view renders right after.
  const grid = useDeferredValue(view) === "grid";
  return (
    <SectionCard
      dense
      title={title}
      subtitle={OVERVIEW_COPY.seedBlurb(totalRows)}
      action={
        hasGrid ? (
          <ToggleButtonGroup
            exclusive
            size="small"
            value={view}
            // One view is always picked; clicking it again keeps it.
            onChange={(_, next) => next && setView(next)}
            aria-label={OVERVIEW_COPY.startingViewLabel}
            sx={{ flexShrink: 0 }}
          >
            {Object.entries(OVERVIEW_COPY.startingViews).map(([id, label]) => (
              <ToggleButton key={id} value={id}>
                {label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        ) : (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setShowCode(!showCode)}
            aria-expanded={showCode}
            sx={{ flexShrink: 0 }}
          >
            {showCode ? OVERVIEW_COPY.startingHide : OVERVIEW_COPY.startingShow}
          </Button>
        )
      }
    >
      {hasGrid && (
        <Stack
          divider={
            <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
          }
        >
          {collections.map((c) => {
            const open = grid && openTable === c.name;
            const row = (
              <>
                <Iconify
                  icon="solar:database-linear"
                  width={16}
                  sx={{ color: "text.tertiary", flexShrink: 0 }}
                />
                <Typography
                  component="span"
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    fontFamily: MONO,
                    flex: 1,
                    minWidth: 0,
                    textAlign: "left",
                  }}
                >
                  {c.name}
                </Typography>
                <RowCount rows={c.rows} />
              </>
            );
            const rowSx = {
              display: "flex",
              alignItems: "center",
              gap: 2,
              width: 1,
              px: 2.5,
              py: 1,
            };
            // An empty table has no rows to show, so it doesn't open.
            if (!c.rows)
              return (
                <Box key={c.name} sx={rowSx}>
                  {row}
                  <Box sx={{ width: 16, flexShrink: 0 }} />
                </Box>
              );
            return (
              <Box key={c.name}>
                <ButtonBase
                  onClick={() => setOpenTable(open ? null : c.name)}
                  aria-expanded={open}
                  // In JSON view the list only names the tables.
                  disabled={!grid}
                  sx={{
                    ...rowSx,
                    "&:hover, &.Mui-focusVisible": { bgcolor: "action.hover" },
                  }}
                >
                  {row}
                  <Iconify
                    icon="solar:alt-arrow-down-linear"
                    width={16}
                    sx={{
                      color: "text.tertiary",
                      flexShrink: 0,
                      transform: open ? "rotate(180deg)" : "none",
                      visibility: grid ? "visible" : "hidden",
                      transition: (theme) =>
                        theme.transitions.create("transform"),
                      "@media (prefers-reduced-motion: reduce)": {
                        transition: "none",
                      },
                    }}
                  />
                </ButtonBase>
                <Collapse in={open} timeout={timeout} unmountOnExit>
                  <StartingDataGrid
                    name={c.name}
                    collection={baseEnvironment[c.name]}
                    schemaColumns={tableColumns?.[c.name]}
                  />
                </Collapse>
              </Box>
            );
          })}
        </Stack>
      )}
      <Collapse
        in={hasGrid ? !grid : showCode}
        timeout={timeout}
        unmountOnExit
        // The JSON opens below the table list, often off screen: bring it up
        // so the switch shows.
        onEntered={(node) =>
          node.scrollIntoView?.({
            behavior: reduceMotion ? "auto" : "smooth",
            block: "nearest",
          })
        }
        sx={{ scrollMarginTop: 16 }}
      >
        <Box
          sx={{
            borderTop: hasGrid ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <StartingDataJson baseEnvironment={baseEnvironment} />
        </Box>
      </Collapse>
    </SectionCard>
  );
}
StartingDataCard.propTypes = {
  baseEnvironment: PropTypes.oneOfType([
    PropTypes.object,
    PropTypes.array,
    PropTypes.string,
  ]).isRequired,
  tableColumns: PropTypes.object,
  title: PropTypes.string,
};
