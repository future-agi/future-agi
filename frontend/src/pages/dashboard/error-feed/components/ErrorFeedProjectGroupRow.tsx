import { TableCell, TableRow, Typography } from "@mui/material";

interface ErrorFeedProjectGroupRowProps {
  label: string;
  count: number;
  colSpan: number;
}

// A plain full-width header above one project's issues. Local to Error Feed:
// the Epochs page groups the same way and the two can share a component later.
export default function ErrorFeedProjectGroupRow({
  label,
  count,
  colSpan,
}: ErrorFeedProjectGroupRowProps) {
  return (
    <TableRow data-testid="project-group-header">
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
        <Typography
          component="span"
          typography="s2_1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {label}
        </Typography>
        <Typography component="span" typography="s2_1" color="text.secondary">
          {` · ${count} ${count === 1 ? "issue" : "issues"}`}
        </Typography>
      </TableCell>
    </TableRow>
  );
}
