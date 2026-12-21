import type { ReactNode } from "react";
import { Box, Skeleton, Typography } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

/** A row whose value is still loading: its real label, a bar where the value will be. */
function PlanRowSkeletonBase({
  label,
  width = 160,
}: {
  label: ReactNode;
  width?: number | string;
}) {
  return (
    <PlanRow label={label}>
      <Skeleton
        variant="rounded"
        width={width}
        height={20}
        // The design system's skeleton tone, which reads on the drawer in both themes.
        sx={{ bgcolor: "divider" }}
      />
    </PlanRow>
  );
}

export const PlanRowSkeleton = withStockDensity(PlanRowSkeletonBase);

type Props = {
  label: ReactNode;
  labelId?: string;
  // The control the label names, when the value is one.
  htmlFor?: string;
  action?: ReactNode;
  // Opens under the row across its full width.
  detail?: ReactNode;
  children?: ReactNode;
};

/**
 * One row of the run plan: label column, value, an optional action on the right and detail under it, hairline above. The first row of a
 * group drops its hairline.
 */
export default function PlanRow({
  label,
  labelId,
  htmlFor,
  action,
  detail,
  children,
}: Props) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "130px minmax(0, 1fr) auto",
        columnGap: 1.5,
        // Keeps a focused field's ring clear of the detail line under it.
        rowGap: 0.75,
        alignItems: "center",
        minHeight: 38,
        py: 0.5,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0 },
      }}
    >
      <Typography
        component={htmlFor ? "label" : "span"}
        id={labelId}
        htmlFor={htmlFor}
        sx={{ typography: "s1", color: "text.secondary" }}
      >
        {label}
      </Typography>
      <Box sx={{ minWidth: 0, typography: "s1" }}>{children}</Box>
      <Box>{action}</Box>
      {detail && <Box sx={{ gridColumn: "1 / -1", minWidth: 0 }}>{detail}</Box>}
    </Box>
  );
}
