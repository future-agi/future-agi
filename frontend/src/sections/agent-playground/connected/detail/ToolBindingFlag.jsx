import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";

// Mirrors futureagi/simulate/services/harness_failure_attribution.py BINDING_WORDS & EXPECTED_SHAPE.
const BINDING_WORDS = {
  factory_created:
    "Built inside a function per conversation, not at module level",
  not_module_level: "Not defined at module level in its module",
  no_entrypoint: "No implementation was found",
  started_as_script:
    "Agent started as a script, so the test world can't intercept its tools",
  import_failed: "Its module failed to import in the test world",
  call_failed: "Every call failed before reaching the test world",
};

const EXPECTED_SHAPE = {
  python:
    "Define each Python tool as a module-level function, class method, or serve it over HTTP.",
  node: "Export each Node/TypeScript tool at module level or serve it over HTTP.",
  default: "Define each tool at module level or serve it over HTTP.",
};

const expectedShapeFor = (flag) => {
  const path = typeof flag?.path === "string" ? flag.path.toLowerCase() : "";
  if (/\.(?:[cm]?[jt]sx?)$/.test(path)) return EXPECTED_SHAPE.node;
  if (path.endsWith(".py")) return EXPECTED_SHAPE.python;
  if (
    flag?.binding === "started_as_script" ||
    flag?.binding === "import_failed"
  ) {
    return EXPECTED_SHAPE.python;
  }
  return EXPECTED_SHAPE.default;
};

const toolBindingTooltip = (flag) => {
  if (!flag || !flag.binding || flag.binding === "bound") return "";
  const reason =
    BINDING_WORDS[flag.binding] ||
    "This tool isn't in a shape the test world can bind";
  const site = flag.path
    ? flag.line != null
      ? ` (${flag.path}:${flag.line})`
      : ` (${flag.path})`
    : "";
  return `${reason}${site}. ${expectedShapeFor(flag)}`;
};

export default function ToolBindingFlag({ flag }) {
  const text = toolBindingTooltip(flag);
  if (!text) return null;
  const label = flag?.name ? `${flag.name}: ${text}` : text;
  return (
    <CustomTooltip title={text} show type="dark" arrow size="small">
      <Box
        component="span"
        role="img"
        aria-label={label}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          color: "status.warning.fg",
          cursor: "default",
          flexShrink: 0,
        }}
      >
        <Iconify icon="solar:danger-triangle-linear" width={14} />
      </Box>
    </CustomTooltip>
  );
}

ToolBindingFlag.propTypes = {
  flag: PropTypes.shape({
    name: PropTypes.string,
    binding: PropTypes.string,
    path: PropTypes.string,
    line: PropTypes.number,
  }),
};
