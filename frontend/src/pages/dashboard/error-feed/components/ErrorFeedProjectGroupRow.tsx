import type { MouseEvent } from "react";
import {
  Box,
  IconButton,
  Link,
  TableCell,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";

interface ErrorFeedProjectGroupRowProps {
  label: string;
  count: number;
  colSpan: number;
  open: boolean;
  onToggle: () => void;
  /** The project's page in Tracing; absent for issues with no project. */
  projectHref?: string;
}

// A full-width header above one project's issues. A chevron leads it; the
// chevron, or a click anywhere else on the row, folds the project's issues.
// The name still opens the project. Local to Error Feed: the Epochs page
// groups the same way and the two can share a component later.
export default function ErrorFeedProjectGroupRow({
  label,
  count,
  colSpan,
  open,
  onToggle,
  projectHref,
}: ErrorFeedProjectGroupRowProps) {
  const name = (
    <Typography
      component="span"
      typography="s2_1"
      fontWeight="fontWeightMedium"
      color="text.primary"
    >
      {label}
    </Typography>
  );
  return (
    <TableRow
      data-testid="project-group-header"
      onClick={onToggle}
      sx={{ cursor: "pointer" }}
    >
      <TableCell
        colSpan={colSpan}
        sx={{
          py: 1,
          px: 1.5,
          bgcolor: "background.neutral",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
          <IconButton
            size="small"
            aria-label={`${open ? "Collapse" : "Expand"} ${label}`}
            aria-expanded={open}
            onClick={(e: MouseEvent) => {
              e.stopPropagation();
              onToggle();
            }}
            sx={{ ml: -0.5, p: 0.25, color: "text.secondary" }}
          >
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={14}
              sx={{
                transition: "transform 150ms ease",
                transform: open ? "none" : "rotate(-90deg)",
              }}
            />
          </IconButton>
          {projectHref ? (
            <Tooltip
              describeChild
              arrow
              placement="top-start"
              title="Open this project in Tracing"
            >
              <Link
                component={RouterLink}
                href={projectHref}
                underline="hover"
                color="inherit"
                onClick={(e: MouseEvent) => e.stopPropagation()}
              >
                {name}
              </Link>
            </Tooltip>
          ) : (
            name
          )}
          <Typography component="span" typography="s2_1" color="text.secondary">
            {` · ${count} ${count === 1 ? "issue" : "issues"}`}
          </Typography>
        </Box>
      </TableCell>
    </TableRow>
  );
}
