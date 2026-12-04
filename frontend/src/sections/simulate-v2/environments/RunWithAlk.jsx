import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import WhichClientDrawer from "../components/WhichClientDrawer";
import {
  ALK_BOUNDARIES,
  ALK_CLOUD_ONLY,
  ALK_DOC_LINKS,
  ALK_NEEDS,
  alkCommandsOf,
} from "../_mock/alkLocal";

const MONO = "ui-monospace, Menlo, monospace";

/* A small heading over one block of the opened panel. */
function Block({ title, children }) {
  return (
    <Box>
      <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
        {title}
      </Typography>
      {children}
    </Box>
  );
}
Block.propTypes = { title: PropTypes.string, children: PropTypes.node };

const STATE_COLOR = {
  Off: "text.tertiary",
  None: "status.success.fg",
  On: "status.warning.fg",
};

/* A quiet outlined tag: a state, or one item of a list. */
function Tag({ color = "text.secondary", children }) {
  return (
    <Box
      component="span"
      sx={{
        typography: "s3",
        color,
        px: 0.75,
        borderRadius: "4px",
        border: "1px solid",
        borderColor: "divider",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}
Tag.propTypes = { color: PropTypes.string, children: PropTypes.node };

/*
  The other place an agent from code can run: your machine, with ALK. Folded
  under Where it runs — hosted stays the default — and opened to the install
  commands, what leaves your machine, what it needs and what stays in the
  cloud product.
*/
export default function RunWithAlk({ path, count }) {
  const [open, setOpen] = useState(false);
  const [guide, setGuide] = useState(false);
  return (
    <Box>
      <Button
        variant="outlined"
        size="small"
        color="inherit"
        onClick={() => setOpen((o) => !o)}
        startIcon={<Iconify icon="solar:laptop-2-linear" width={14} />}
        endIcon={
          <Iconify
            icon={
              open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            width={12}
          />
        }
      >
        Run it on your machine with ALK
      </Button>
      {open && (
        <Stack spacing={2} sx={{ mt: 1.5 }}>
          <Block title="Install">
            <CodeBlock code={alkCommandsOf({ path, count })} />
          </Block>
          <Block title="What leaves your machine">
            <Box
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                overflow: "hidden",
              }}
            >
              {ALK_BOUNDARIES.map((r, i) => (
                <Stack
                  key={r.id}
                  direction="row"
                  alignItems="center"
                  spacing={1.5}
                  sx={{
                    px: 1.5,
                    py: 0.75,
                    borderTop: i ? "1px solid" : "none",
                    borderColor: "divider",
                  }}
                >
                  <Typography sx={{ typography: "s2", width: 190, flexShrink: 0 }}>
                    {r.what}
                  </Typography>
                  <Box sx={{ width: 84, flexShrink: 0 }}>
                    <Tag color={STATE_COLOR[r.state]}>{r.state}</Tag>
                  </Box>
                  <Typography
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      flex: 1,
                      ...(/=|^agent-learn/.test(r.detail) && {
                        fontFamily: MONO,
                      }),
                    }}
                    noWrap
                  >
                    {r.detail}
                  </Typography>
                </Stack>
              ))}
            </Box>
          </Block>
          <Block title="Needs">
            <Stack direction="row" flexWrap="wrap" sx={{ gap: 0.75 }}>
              {ALK_NEEDS.map((r) => (
                <Tag key={r.id}>{`${r.label} · ${r.detail}`}</Tag>
              ))}
            </Stack>
          </Block>
          <Block title="Cloud only">
            <Stack direction="row" flexWrap="wrap" sx={{ gap: 0.75 }}>
              {ALK_CLOUD_ONLY.map((x) => (
                <Tag key={x}>{x}</Tag>
              ))}
            </Stack>
          </Block>
          <Stack direction="row" spacing={2}>
            {ALK_DOC_LINKS.map((l) => (
              <Link
                key={l.label}
                href={l.href}
                target="_blank"
                rel="noopener noreferrer"
                underline="hover"
                sx={{
                  typography: "s3",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  fontFamily: MONO,
                }}
              >
                {l.label}
                <Iconify icon="solar:arrow-right-up-linear" width={12} />
              </Link>
            ))}
            <Link
              component="button"
              type="button"
              underline="hover"
              onClick={() => setGuide(true)}
              sx={{ typography: "s3", fontFamily: MONO }}
            >
              Which client to use?
            </Link>
          </Stack>
        </Stack>
      )}
      <WhichClientDrawer open={guide} onClose={() => setGuide(false)} />
    </Box>
  );
}
RunWithAlk.propTypes = {
  /* The agent's folder on disk, for the harness's --path. */
  path: PropTypes.string,
  count: PropTypes.number,
};
