import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { heldReasonOf } from "../_mock/heldReasons";
import { scenarioTitle } from "../_mock/scenarios";
import { areaOfRowId } from "../_mock/readiness";
import { StatusDot } from "../components/primitives";

/* Under the Run dialog's verdict: the held-back scenarios, grouped by their
   plain reason, each reason opening on the scenarios it holds and the
   check's own words; then the ones that changed since they were last proved
   (handover, Karthik 19 Nov; grouped by reason 30 Nov). */
export default function RunHeldNotes({
  report,
  scenarios,
  staleIds,
  envHeld,
  /* (areaId) → open that line in Ready to run, where the fix is. */
  onFix,
}) {
  const [openId, setOpenId] = useState(null);
  /* Reasons whose full scenario list is shown (past the first few names). */
  const [allNames, setAllNames] = useState({});
  /* Held for this agent (readiness) and held on this environment version. */
  const held = [
    ...(report?.scope?.blocked || []).map((b) => ({
      id: b.id,
      title: b.title,
      ...heldReasonOf(b, report.rows),
    })),
    ...(envHeld || []).map((b) => ({
      ...b,
      plain: b.plain
        ? `${b.plain.replace(/\.$/, "")}.`
        : "It can't run on this environment version.",
    })),
  ];
  const byId = new Map((scenarios || []).map((s) => [s.id, s]));
  /* The name the Scenarios table shows. */
  const nameOf = (id, fallback) => {
    const row = byId.get(id);
    return (
      row?.summary ||
      scenarioTitle(row?.title) ||
      row?.name ||
      fallback ||
      "A scenario"
    );
  };
  /* Changed since last proved: the name, with its rule in grey (same-named
     scenarios sit under different rules). */
  const stale = (staleIds || []).map((id) => ({
    id,
    name: nameOf(id),
    rule: String(scenarioTitle(byId.get(id)?.title) || "").replace(/\.+$/, ""),
  }));
  /* Same name under different rules reads as one line, its rules below. */
  const groups = Object.values(
    stale.reduce((m, x) => {
      (m[x.name] = m[x.name] || { name: x.name, rules: [] }).rules.push(
        x.rule && x.rule !== x.name ? x.rule : "",
      );
      return m;
    }, {}),
  );
  /* Held back by reason: the scenarios it holds (same name once, with a
     count) and the check's words, said once. */
  const reasons = Object.values(
    held.reduce((m, b) => {
      const plain = String(b.plain || "Held back").replace(/\.$/, "");
      const r = (m[plain] = m[plain] || {
        key: plain,
        plain,
        ids: [],
        names: [],
        details: [],
        areas: [],
      });
      r.ids.push(b.id);
      const name = nameOf(b.id, b.title);
      const seen = r.names.find((n) => n.name === name);
      if (seen) seen.count += 1;
      else r.names.push({ name, count: 1 });
      String(b.detail || "")
        .split("\n")
        .filter(Boolean)
        .forEach((d) => {
          if (!r.details.includes(d)) r.details.push(d);
        });
      (report?.rows || [])
        .filter((row) => row.blocks && (row.affected || []).includes(b.id))
        .forEach((row) => {
          /* The Ready to run line that fixes it: the area whose rows
             block it. */
          const area = areaOfRowId(row.id);
          if (area && !r.areas.some((x) => x.id === area.id))
            r.areas.push(area);
        });
      return m;
    }, {}),
  );
  /* Where the first reason is fixed, for the header's "How to fix". */
  const firstArea = reasons.find((r) => r.areas.length)?.areas[0] || null;
  if (!held.length && !stale.length) return null;
  const SHOW = 3;
  /* Scenario names shown before "Show all". */
  const NAMES = 5;

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
      }}
    >
      {held.length > 0 && (
        <NoteRow
          label="Held back"
          count={held.length}
          note="never sent, recorded as not run"
          action={
            onFix && firstArea ? (
              <ButtonBase
                onClick={() => onFix(firstArea.id)}
                sx={{
                  typography: "label_sm",
                  color: "text.primary",
                  gap: 0.25,
                  "&:hover": { textDecoration: "underline" },
                }}
              >
                How to fix
                <Iconify icon="solar:arrow-down-linear" width={12} />
              </ButtonBase>
            ) : null
          }
        >
          {/* One line per reason, not per scenario (30 Nov: ten rows of
              the same sentence read as clutter). Each opens on the
              scenarios it holds — same names once, × how many — and the
              check's own words. */}
          <Box sx={{ mx: -1.5 }}>
            {reasons.map((r) => {
              const open = openId === r.key;
              return (
                <Box
                  key={r.key}
                  sx={{
                    borderTop: "1px solid",
                    borderColor: "divider",
                    px: 1.5,
                  }}
                >
                  <ButtonBase
                    onClick={() => setOpenId(open ? null : r.key)}
                    aria-expanded={open}
                    sx={{
                      width: "100%",
                      justifyContent: "flex-start",
                      textAlign: "left",
                      gap: 1,
                      py: 0.875,
                    }}
                  >
                    <StatusDot status="failed" size={6} />
                    <Typography
                      noWrap
                      title={r.plain}
                      sx={{ typography: "body_sm", flex: 1, minWidth: 0 }}
                    >
                      {r.plain}
                    </Typography>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        flexShrink: 0,
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {`${r.ids.length} scenario${r.ids.length === 1 ? "" : "s"}`}
                    </Typography>
                    <Iconify
                      icon="solar:alt-arrow-down-linear"
                      width={14}
                      sx={{
                        flexShrink: 0,
                        color: "text.secondary",
                        transition: (theme) =>
                          theme.transitions.create("transform"),
                        transform: open ? "rotate(180deg)" : "none",
                      }}
                    />
                  </ButtonBase>
                  <Collapse in={open} unmountOnExit>
                    {/* The same label/value grid as Ready to run's opened
                        lines: which scenarios, what the check saw (its own
                        words, as plain text), and the line that fixes it. */}
                    <Box
                      sx={{
                        display: "grid",
                        gridTemplateColumns: "96px minmax(0, 1fr)",
                        columnGap: 1.5,
                        rowGap: 0.75,
                        typography: "caption",
                        /* Under the reason's text, past its dot. */
                        pl: 2.5,
                        pb: 1.25,
                      }}
                    >
                      <Box sx={{ color: "text.secondary" }}>Scenarios</Box>
                      <Stack spacing={0.25} minWidth={0}>
                        {(allNames[r.key]
                          ? r.names
                          : r.names.slice(0, NAMES)
                        ).map((n) => (
                          <Typography
                            key={n.name}
                            noWrap
                            title={n.name}
                            sx={{
                              typography: "body_sm",
                              color: "text.primary",
                            }}
                          >
                            {n.name}
                            {n.count > 1 && (
                              <Box
                                component="span"
                                sx={{ color: "text.tertiary" }}
                              >
                                {` × ${n.count}`}
                              </Box>
                            )}
                          </Typography>
                        ))}
                        {r.names.length > NAMES && (
                          <ButtonBase
                            onClick={() =>
                              setAllNames((a) => ({
                                ...a,
                                [r.key]: !a[r.key],
                              }))
                            }
                            sx={{
                              alignSelf: "flex-start",
                              typography: "s3",
                              color: "text.secondary",
                              "&:hover": { color: "text.primary" },
                            }}
                          >
                            {allNames[r.key]
                              ? "Show fewer"
                              : `Show all ${r.names.length}`}
                          </ButtonBase>
                        )}
                      </Stack>
                      {r.details.length > 0 && (
                        <>
                          <Box sx={{ color: "text.secondary" }}>
                            What we saw
                          </Box>
                          <Stack spacing={0.25} minWidth={0}>
                            {r.details.map((d) => (
                              <Typography
                                key={d}
                                sx={{
                                  typography: "body_sm",
                                  color: "text.primary",
                                }}
                              >
                                {/* "Multi-turn continuity: The conversation…"
                                    → the check's name quietly, then its words. */}
                                {/^[^:]{2,40}:\s/.test(d) ? (
                                  <>
                                    <Box
                                      component="span"
                                      sx={{ color: "text.secondary" }}
                                    >
                                      {`${d.split(/:\s/)[0]} · `}
                                    </Box>
                                    {d.replace(/^[^:]{2,40}:\s/, "")}
                                  </>
                                ) : (
                                  d
                                )}
                              </Typography>
                            ))}
                          </Stack>
                        </>
                      )}
                      {r.areas.length > 0 && (
                        <>
                          <Box sx={{ color: "text.secondary", pt: 0.5 }}>
                            Fix
                          </Box>
                          <Stack direction="row" gap={0.75} flexWrap="wrap">
                            {r.areas.map((area) =>
                              onFix ? (
                                <Button
                                  key={area.id}
                                  size="small"
                                  variant="outlined"
                                  onClick={() => onFix(area.id)}
                                  endIcon={
                                    <Iconify
                                      icon="solar:arrow-down-linear"
                                      width={14}
                                    />
                                  }
                                >
                                  {area.label}
                                </Button>
                              ) : (
                                <Typography
                                  key={area.id}
                                  sx={{
                                    typography: "s3",
                                    color: "text.primary",
                                  }}
                                >
                                  {`Ready to run · ${area.label}`}
                                </Typography>
                              ),
                            )}
                          </Stack>
                        </>
                      )}
                    </Box>
                  </Collapse>
                </Box>
              );
            })}
          </Box>
        </NoteRow>
      )}
      {stale.length > 0 && (
        <NoteRow
          label="Changed since proved"
          count={stale.length}
          tip="Validate them before relying on the results"
        >
          <Stack spacing={0.5}>
            {groups.slice(0, SHOW).map((g) => (
              <Box key={g.name} minWidth={0}>
                <Typography
                  noWrap
                  title={g.name}
                  sx={{ typography: "body_sm" }}
                >
                  {g.name}
                  {g.rules.length > 1 && (
                    <Box component="span" sx={{ color: "text.secondary" }}>
                      {` × ${g.rules.length}`}
                    </Box>
                  )}
                </Typography>
                {g.rules.some(Boolean) && (
                  <Typography
                    noWrap
                    title={g.rules.filter(Boolean).join("\n")}
                    sx={{ typography: "s3", color: "text.disabled" }}
                  >
                    {g.rules.filter(Boolean).join(" · ")}
                  </Typography>
                )}
              </Box>
            ))}
            {groups.length > SHOW && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {`+${groups.length - SHOW} more`}
              </Typography>
            )}
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              Validate them before relying on the results.
            </Typography>
          </Stack>
        </NoteRow>
      )}
    </Box>
  );
}

function NoteRow({ label, count, tip, note, action, children }) {
  return (
    <Box
      sx={{
        display: "grid",
        rowGap: 0.5,
        px: 1.5,
        pt: 1,
        pb: note ? 0 : 1,
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography
          title={tip}
          sx={{
            typography: "title_xs",
            color: "text.primary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {label}
          <Box
            component="span"
            sx={{ color: "text.secondary", fontWeight: 400 }}
          >
            {` · ${count}`}
          </Box>
          {note && (
            <Box
              component="span"
              sx={{ typography: "caption", color: "text.tertiary" }}
            >
              {` · ${note}`}
            </Box>
          )}
        </Typography>
        {action}
      </Stack>
      <Box minWidth={0}>{children}</Box>
    </Box>
  );
}
NoteRow.propTypes = {
  label: PropTypes.string,
  count: PropTypes.number,
  tip: PropTypes.string,
  note: PropTypes.string,
  action: PropTypes.node,
  children: PropTypes.node,
};

RunHeldNotes.propTypes = {
  onFix: PropTypes.func,
  report: PropTypes.object,
  scenarios: PropTypes.array,
  staleIds: PropTypes.array,
  envHeld: PropTypes.array,
};
