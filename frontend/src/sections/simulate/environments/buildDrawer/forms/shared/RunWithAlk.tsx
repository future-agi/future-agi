import { useId, useState } from "react";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { MONO } from "../formBits";
import CodeSnippet from "./CodeSnippet";
import {
  ALK_CLOUD_ONLY,
  ALK_DOC_LINKS,
  ALK_NEEDS,
  ALK_NETWORK_ROWS,
  ALK_TOGGLE_LABEL,
  DEFAULT_REPO_PATH,
  DEFAULT_RUN_COUNT,
  buildAlkInstallSnippet,
} from "./runWithAlk.constants";

export interface RunWithAlkProps {
  /** Local folder path interpolated into the ALK harness command. */
  path?: string;
  /** Default scenario count passed to `--count`. */
  count?: number;
}

const SECTION_HEADING_SX = {
  typography: "s1",
  fontWeight: 600,
  color: "text.primary",
  mb: 0.75,
} as const;

const CHIP_SX = {
  display: "inline-flex",
  alignItems: "center",
  gap: 0.5,
  px: 1,
  py: 0.375,
  borderRadius: "4px",
  border: "1px solid",
  borderColor: "divider",
  bgcolor: "background.paper",
  typography: "s3",
  color: "text.secondary",
} as const;

/**
 * Self-contained disclosure panel showing how to run a code agent locally
 * with open-source Agent Learning Kit (ALK) and what leaves the machine.
 * Starts closed so hosted builds remain the default; makes no network calls.
 */
export default function RunWithAlk({
  path = DEFAULT_REPO_PATH,
  count = DEFAULT_RUN_COUNT,
}: RunWithAlkProps) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const installSnippet = buildAlkInstallSnippet(path, count);

  return (
    <Box data-testid="run-with-alk">
      <Button
        type="button"
        variant="outlined"
        size="small"
        color="inherit"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((prev) => !prev)}
        startIcon={<Iconify icon="solar:laptop-2-linear" width={14} />}
        endIcon={
          <Iconify
            icon={
              open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            width={12}
          />
        }
        sx={{
          borderColor: "divider",
          bgcolor: "background.paper",
          color: "text.primary",
          "&:hover": {
            borderColor: "border.hover",
            bgcolor: "action.hover",
          },
        }}
      >
        {ALK_TOGGLE_LABEL}
      </Button>

      {open && (
        <Stack id={panelId} spacing={2} sx={{ mt: 1.5 }}>
          <Box>
            <Typography sx={SECTION_HEADING_SX}>Install</Typography>
            <CodeSnippet code={installSnippet} />
          </Box>

          <Box>
            <Typography sx={SECTION_HEADING_SX}>
              What leaves your machine
            </Typography>
            <Box
              role="table"
              aria-label="What leaves your machine"
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                bgcolor: "background.paper",
                overflow: "hidden",
              }}
            >
              {ALK_NETWORK_ROWS.map((row, index) => {
                const statusKey =
                  row.tone === "success" ? "status.success" : "status.neutral";
                return (
                  <Box
                    key={row.id}
                    role="row"
                    data-testid={`run-with-alk-row-${row.id}`}
                    sx={{
                      display: "grid",
                      gridTemplateColumns: {
                        xs: "1fr",
                        sm: "minmax(148px, 1.1fr) auto minmax(0, 1.9fr)",
                      },
                      alignItems: "center",
                      columnGap: 1.5,
                      rowGap: 0.5,
                      px: 1.5,
                      py: 1,
                      borderTop: index > 0 ? "1px solid" : "none",
                      borderColor: "divider",
                    }}
                  >
                    <Typography
                      role="cell"
                      sx={{ typography: "s1", color: "text.primary" }}
                    >
                      {row.label}
                    </Typography>
                    <Box role="cell" sx={{ justifySelf: "start" }}>
                      <Box
                        component="span"
                        sx={{
                          display: "inline-flex",
                          alignItems: "center",
                          px: 0.875,
                          py: 0.25,
                          borderRadius: "4px",
                          border: "1px solid",
                          borderColor: `${statusKey}.border`,
                          bgcolor: `${statusKey}.bg`,
                          color: `${statusKey}.fg`,
                          typography: "s3",
                          fontWeight: 500,
                          whiteSpace: "nowrap",
                        }}
                      >
                        {row.badge}
                      </Box>
                    </Box>
                    <Typography
                      role="cell"
                      sx={{ typography: "s1", color: "text.secondary" }}
                    >
                      {row.detail.map((segment) =>
                        segment.mono ? (
                          <Box
                            key={segment.text}
                            component="code"
                            sx={{
                              fontFamily: MONO,
                              typography: "s3",
                              color: "text.primary",
                            }}
                          >
                            {segment.text}
                          </Box>
                        ) : (
                          segment.text
                        ),
                      )}
                    </Typography>
                  </Box>
                );
              })}
            </Box>
          </Box>

          <Box>
            <Typography sx={SECTION_HEADING_SX}>Needs</Typography>
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
              {ALK_NEEDS.map((need) => (
                <Box key={need.id} component="span" sx={CHIP_SX}>
                  <Box
                    component="span"
                    sx={{ color: "text.primary", fontWeight: 500 }}
                  >
                    {need.label}
                  </Box>
                  <Box component="span" aria-hidden="true">
                    ·
                  </Box>
                  <Box component="span">{need.detail}</Box>
                </Box>
              ))}
            </Box>
          </Box>

          <Box>
            <Typography sx={SECTION_HEADING_SX}>Cloud only</Typography>
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
              {ALK_CLOUD_ONLY.map((item) => (
                <Box
                  key={item}
                  component="span"
                  sx={{ ...CHIP_SX, color: "text.primary", fontWeight: 500 }}
                >
                  {item}
                </Box>
              ))}
            </Box>
          </Box>

          <Box
            sx={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              gap: 2,
            }}
          >
            {ALK_DOC_LINKS.map((link) => (
              <Link
                key={link.id}
                href={link.href}
                target="_blank"
                rel="noopener noreferrer"
                underline="hover"
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  typography: "s1",
                  fontWeight: 500,
                  color: "text.link",
                }}
              >
                {link.label}
                <Iconify icon="solar:arrow-right-up-linear" width={13} />
              </Link>
            ))}
          </Box>
        </Stack>
      )}
    </Box>
  );
}
