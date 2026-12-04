import { Fragment, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Chip,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import SideDrawer from "./SideDrawer";
import { ALK_PLATFORM_MAP, CLIENTS, DEPRECATIONS } from "../_mock/clientGuide";

const MONO = "ui-monospace, Menlo, monospace";

/* A plain key-value table: header row, then one bordered row per entry. */
function SpecTable({ columns, rows }) {
  const template = columns.map((c) => c.width || "1fr").join(" ");
  const cellSx = { px: 1.5, py: 1, minWidth: 0 };
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflowX: "auto",
      }}
    >
      <Box
        sx={{ display: "grid", gridTemplateColumns: template, minWidth: 560 }}
      >
        {columns.map((c) => (
          <Typography
            key={c.id}
            sx={{
              ...cellSx,
              typography: "s3",
              fontWeight: 600,
              color: "text.secondary",
              bgcolor: "background.neutral",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {c.label}
          </Typography>
        ))}
        {rows.map((r, i) => (
          <Fragment key={r.id}>
            {columns.map((c) => (
              <Box
                key={c.id}
                sx={{
                  ...cellSx,
                  borderBottom: i < rows.length - 1 ? "1px solid" : 0,
                  borderColor: "divider",
                }}
              >
                {c.render ? (
                  c.render(r)
                ) : (
                  <Typography sx={{ typography: "s2" }}>{r[c.id]}</Typography>
                )}
              </Box>
            ))}
          </Fragment>
        ))}
      </Box>
    </Box>
  );
}
SpecTable.propTypes = {
  columns: PropTypes.array.isRequired,
  rows: PropTypes.array.isRequired,
};

function Section({ title, note, children }) {
  return (
    <Stack spacing={1}>
      <Box>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {title}
        </Typography>
        {note && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {note}
          </Typography>
        )}
      </Box>
      {children}
    </Stack>
  );
}
Section.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.string,
  children: PropTypes.node,
};

const CLIENT_COLUMNS = [
  {
    id: "name",
    label: "Client",
    width: "150px",
    render: (r) => (
      <Stack spacing={0.25}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {r.name}
        </Typography>
        <Typography
          sx={{
            typography: "s3",
            fontFamily: MONO,
            color: "text.secondary",
            wordBreak: "break-word",
          }}
        >
          {r.install}
        </Typography>
      </Stack>
    ),
  },
  { id: "useFor", label: "Use it for" },
  { id: "runs", label: "Runs where" },
  { id: "notFor", label: "Not for", width: "0.8fr" },
];

const MAP_COLUMNS = [
  {
    id: "fn",
    label: "ALK part",
    width: "170px",
    render: (r) => (
      <Typography
        sx={{
          typography: "s2",
          ...(r.fn.startsWith("agent-learn") && { fontFamily: MONO }),
        }}
      >
        {r.fn}
      </Typography>
    ),
  },
  { id: "does", label: "What it does" },
  { id: "lives", label: "Where it lives" },
];

/* One deprecation: notice, tests, then the guide's steps when opened. */
function Deprecation({ dep }) {
  const [open, setOpen] = useState(false);
  const { passed, total } = dep.tests;
  return (
    <Box sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}>
      <ButtonBase
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        sx={{
          width: 1,
          justifyContent: "flex-start",
          textAlign: "left",
          px: 1.5,
          py: 1.25,
        }}
      >
        <Stack
          direction="row"
          spacing={1.5}
          alignItems="flex-start"
          sx={{ width: 1 }}
        >
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={16}
            sx={{ mt: 0.25, color: "text.secondary", flexShrink: 0 }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {`${dep.from} → ${dep.to}`}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {`${dep.noticeOn} · ${dep.removedOn} · compatibility tests ${passed} of ${total} pass`}
            </Typography>
          </Box>
          <Chip
            size="small"
            variant="outlined"
            label={dep.state === "notice" ? "Both work" : "Removed"}
          />
        </Stack>
      </ButtonBase>
      {open && (
        <Stack spacing={1.5} sx={{ px: 1.5, pb: 1.5, pl: 5 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            Migration guide
          </Typography>
          {dep.steps.map((s, i) => (
            <Stack key={s.title} spacing={0.75}>
              <Typography
                sx={{ typography: "s2" }}
              >{`${i + 1}. ${s.title}`}</Typography>
              {s.code && <CodeBlock code={s.code} />}
              {s.before && (
                <Box
                  sx={{
                    display: "grid",
                    gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                    gap: 1,
                  }}
                >
                  <Box minWidth={0}>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        mb: 0.5,
                      }}
                    >
                      Before
                    </Typography>
                    <CodeBlock code={s.before} wrap />
                  </Box>
                  <Box minWidth={0}>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        mb: 0.5,
                      }}
                    >
                      After
                    </Typography>
                    <CodeBlock code={s.after} wrap />
                  </Box>
                </Box>
              )}
            </Stack>
          ))}
          {dep.untested.length > 0 && (
            <Box>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {`Not covered by the tests (${total - passed})`}
              </Typography>
              {dep.untested.map((u) => (
                <Typography
                  key={u}
                  sx={{ typography: "s3", color: "text.secondary" }}
                >
                  {`· ${u}`}
                </Typography>
              ))}
            </Box>
          )}
        </Stack>
      )}
    </Box>
  );
}
Deprecation.propTypes = { dep: PropTypes.object.isRequired };

/**
 * Which client or library to use for what (T49), with the platform-client
 * deprecations and their migration guides (T39). Opened from "Through our
 * SDK" on New agent → Code, and from Run with ALK.
 */
export default function WhichClientDrawer({ open, onClose }) {
  return (
    <SideDrawer open={open} onClose={onClose} width={760}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              Which client to use
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              Anything that touches Future AGI goes through the futureagi SDK
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
        <Stack
          spacing={3}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          <Section title="When to use what">
            <SpecTable columns={CLIENT_COLUMNS} rows={CLIENTS} />
          </Section>
          <Section
            title="Where ALK meets Future AGI"
            note="ALK's own functions stay as they are. Only the parts that reach the platform move to the SDK."
          >
            <SpecTable columns={MAP_COLUMNS} rows={ALK_PLATFORM_MAP} />
          </Section>
          <Section
            title="Deprecations"
            note="Each ships with a migration guide, compatibility tests and notice before removal. traceAI and ALK aren't affected."
          >
            <Stack spacing={1}>
              {DEPRECATIONS.map((d) => (
                <Deprecation key={d.id} dep={d} />
              ))}
            </Stack>
          </Section>
        </Stack>
      </Box>
    </SideDrawer>
  );
}
WhichClientDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
};
