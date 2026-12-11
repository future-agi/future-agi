import {
  Box,
  Button,
  Drawer,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import type { ClientNotice } from "src/api/developer/clientLibraries";
import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { formatNoticeDate } from "./clientLifecycle";

interface ClientMigrationDrawerProps {
  open: boolean;
  notice: ClientNotice | null | undefined;
  onClose: () => void;
}

function drawerSubtitle(notice: ClientNotice): string {
  const replacementLabel = notice.replacement
    ? notice.replacement.package !== notice.package
      ? notice.replacement.package
      : `${notice.replacement.name} (${notice.replacement.package})`
    : "";
  const routeText = replacementLabel
    ? `${notice.package} → ${replacementLabel}`
    : notice.package;
  const stopsDate = formatNoticeDate(notice.unsupported_from);
  if (notice.status === "removed" && notice.removed_in) {
    return `${routeText} · removed in ${notice.package} ${notice.removed_in}`;
  }
  return stopsDate ? `${routeText} · fixes stop ${stopsDate}` : routeText;
}

export default function ClientMigrationDrawer({
  open,
  notice,
  onClose,
}: ClientMigrationDrawerProps) {
  const isOpen = open && Boolean(notice);
  const covered = useDrawerCovered(isOpen);

  if (!notice) return null;

  const stopsDate = formatNoticeDate(notice.unsupported_from);

  return (
    <Drawer
      anchor="right"
      open={isOpen}
      onClose={onClose}
      sx={coveredDrawerSx(covered)}
      PaperProps={{
        sx: {
          width: { xs: "100%", sm: 760 },
          maxWidth: "100%",
        },
      }}
    >
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              sx={{ typography: "m2", fontWeight: 600, color: "text.primary" }}
            >
              {`Move off ${notice.client_name}`}
            </Typography>
            <Typography
              sx={{
                typography: "s1",
                color: "text.secondary",
                display: "block",
              }}
            >
              {drawerSubtitle(notice)}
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
          <Box>
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                mb: 1,
                display: "block",
              }}
            >
              Printed on import
            </Typography>
            <CodeBlock
              code={notice.import_notice}
              wrap
              ariaLabel="Copy import notice"
            />
          </Box>

          <Box>
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 600,
                color: "text.primary",
                mb: 0.75,
              }}
            >
              1. What changes
            </Typography>
            <TableContainer>
              <Table size="small" aria-label="Migration changes">
                <TableHead>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell sx={{ pl: 0, width: "26%" }} />
                    <TableCell sx={{ width: "37%" }}>Old</TableCell>
                    <TableCell sx={{ pr: 1, width: "37%" }}>New</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {notice.migration.map((row) => (
                    <TableRow key={row.label}>
                      <TableCell sx={{ pl: 0, verticalAlign: "top" }}>
                        <Typography
                          sx={{ typography: "s1", color: "text.secondary" }}
                        >
                          {row.label}
                        </Typography>
                      </TableCell>
                      <TableCell sx={{ verticalAlign: "top" }}>
                        <Typography
                          sx={{
                            typography: "code_sm",
                            color: "text.primary",
                            whiteSpace: "pre-wrap",
                            wordBreak: "break-word",
                          }}
                        >
                          {row.old}
                        </Typography>
                      </TableCell>
                      <TableCell sx={{ pr: 1, verticalAlign: "top" }}>
                        <Typography
                          sx={{
                            typography: "code_sm",
                            color: "text.primary",
                            whiteSpace: "pre-wrap",
                            wordBreak: "break-word",
                          }}
                        >
                          {row.new}
                        </Typography>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          </Box>

          <Box>
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 600,
                color: "text.primary",
                mb: 0.75,
              }}
            >
              2. Check compatibility
            </Typography>
            <CodeBlock
              code="fagi doctor --clients"
              ariaLabel="Copy compatibility check command"
            />
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                mt: 0.75,
                display: "block",
              }}
            >
              Lists Future AGI clients found in your repo, their versions, and
              the files that import them.
            </Typography>
          </Box>

          {notice.rollback_pin && (
            <Box>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  color: "text.primary",
                  mb: 0.5,
                }}
              >
                3. Rolling back
              </Typography>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  mb: 1,
                  display: "block",
                }}
              >
                {stopsDate
                  ? `Re-pin to roll back · works until ${stopsDate}`
                  : "Re-pin to roll back"}
              </Typography>
              <CodeBlock
                code={notice.rollback_pin}
                ariaLabel="Copy rollback pin"
              />
            </Box>
          )}
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Not affected: traceAI, agent learning kit
          </Typography>
          {notice.guide_url && (
            <Button
              size="small"
              variant="outlined"
              href={notice.guide_url}
              target="_blank"
              rel="noopener noreferrer"
              endIcon={
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              }
            >
              Full guide
            </Button>
          )}
        </Stack>
      </Box>
    </Drawer>
  );
}
