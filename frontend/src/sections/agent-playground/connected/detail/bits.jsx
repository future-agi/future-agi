import PropTypes from "prop-types";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import { ROW_HEIGHT } from "src/theme/sizes";
import { ROW_HEIGHT as STOCK_ROW_HEIGHT } from "src/theme/stock-density/sizes";
import { useStockDensity, withStockDensity } from "src/theme/stock-density";

// Small pieces shared by the agent detail tabs, from the designer prototype.

export function Pill({ children, tone = "neutral" }) {
  return (
    <Box
      sx={{
        px: 0.75,
        height: 20,
        display: "inline-flex",
        alignItems: "center",
        borderRadius: "4px",
        bgcolor: "action.selected",
        flexShrink: 0,
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          fontWeight: 500,
          color: tone === "primary" ? "primary.main" : "text.secondary",
        }}
      >
        {children}
      </Typography>
    </Box>
  );
}
Pill.propTypes = {
  children: PropTypes.node,
  tone: PropTypes.oneOf(["neutral", "primary"]),
};

export function Card({ title, action, children, sx }) {
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        ...sx,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 1.5,
          minHeight: 36,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          component="div"
          sx={{ typography: "m3", fontWeight: 500, flex: 1 }}
        >
          {title}
        </Typography>
        {action}
      </Stack>
      {/* Its own box, so rows can drop the first top border with :first-of-type. */}
      <Box
        sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}
      >
        {children}
      </Box>
    </Box>
  );
}
Card.propTypes = {
  title: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
};

export function Row({ cells, header = false, onClick, template }) {
  const stock = useStockDensity();
  const clickable = onClick
    ? {
        role: "button",
        tabIndex: 0,
        onClick,
        onKeyDown: (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onClick();
          }
        },
      }
    : {};
  return (
    <Box
      {...clickable}
      sx={{
        display: "grid",
        gridTemplateColumns:
          template ?? `repeat(${cells.length}, minmax(0, 1fr))`,
        gap: 1.5,
        px: 1.5,
        minHeight: header
          ? 28
          : stock
            ? STOCK_ROW_HEIGHT.default
            : ROW_HEIGHT.default,
        alignItems: "center",
        // A header row sits right under its card's title, which already
        // draws that line.
        borderTop: header ? "none" : "1px solid",
        borderColor: "divider",
        cursor: onClick ? "pointer" : "default",
        "&:hover": onClick ? { bgcolor: "action.hover" } : {},
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      {cells.map((c, i) => (
        <Typography
          // eslint-disable-next-line react/no-array-index-key
          key={i}
          component="div"
          noWrap
          sx={{
            typography: "s1",
            fontWeight: header ? 500 : 400,
            color: header ? "text.secondary" : "text.primary",
          }}
        >
          {c}
        </Typography>
      ))}
    </Box>
  );
}
Row.propTypes = {
  cells: PropTypes.array.isRequired,
  header: PropTypes.bool,
  onClick: PropTypes.func,
  template: PropTypes.string,
};

export function QuietTag({ children }) {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: 0.75,
        height: 18,
        borderRadius: "4px",
        flexShrink: 0,
        bgcolor: "action.selected",
        typography: "s2",
        fontWeight: 500,
        lineHeight: 1,
        whiteSpace: "nowrap",
        color: "text.secondary",
      }}
    >
      {children}
    </Box>
  );
}
QuietTag.propTypes = { children: PropTypes.node };

// A text skeleton as tall as the line of text it stands in for. MUI's text
// Skeleton is 1.2em, which is shorter than our line heights, so a loading
// row would be shorter than the row that replaces it.
/** @param {{ sx?: object, [key: string]: any }} props */
function LineSkeletonBase({ sx, ...rest }) {
  return <Skeleton sx={{ height: "1lh", ...sx }} {...rest} />;
}
LineSkeletonBase.propTypes = { sx: PropTypes.object };
export const LineSkeleton = withStockDensity(LineSkeletonBase);

export function LabeledField({
  id,
  label,
  required,
  helper,
  error,
  sx,
  children,
}) {
  const caption = error || helper;
  return (
    <Box sx={sx}>
      <Typography
        component="label"
        htmlFor={id}
        sx={{ display: "block", typography: "s1", fontWeight: 500, mb: 0.5 }}
      >
        {label}
        {required && (
          <Box component="span" sx={{ color: "status.danger.fg", ml: 0.5 }}>
            *
          </Box>
        )}
      </Typography>
      {children}
      {caption && (
        <Typography
          sx={{
            typography: "s3",
            color: error ? "status.danger.fg" : "text.subtitle",
            mt: 0.5,
          }}
        >
          {caption}
        </Typography>
      )}
    </Box>
  );
}
LabeledField.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.node.isRequired,
  required: PropTypes.bool,
  helper: PropTypes.node,
  error: PropTypes.node,
  sx: PropTypes.object,
  children: PropTypes.node,
};
