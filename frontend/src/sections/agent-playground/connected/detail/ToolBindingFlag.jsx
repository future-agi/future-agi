import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";

const BINDING_WORDS = {
  factory_created:
    "Built inside a function per conversation, not at module level",
  not_module_level: "Not defined at module level in its module",
  no_entrypoint: "No implementation was found in the code",
  started_as_script:
    "Agent started as a script, so the test world can't intercept its tools",
  import_failed: "Its module failed to import in the test world",
  call_failed: "Every call failed before reaching the test world",
};

const EXPECTED_SHAPE = {
  python:
    "Define each Python tool as a module-level function, class method, or serve it over HTTP.",
  node: "Export each Node/TypeScript tool at module level or serve it over HTTP.",
  omega:
    "Export each Omega tool at module level (for example, export const myTool = defineTool(...)) or serve it over HTTP.",
  default: "Define each tool at module level or serve it over HTTP.",
};

const expectedShapeFor = (flag, framework) => {
  const fw = typeof framework === "string" ? framework.toLowerCase() : "";
  if (fw === "omega") return EXPECTED_SHAPE.omega;
  if (["node", "nodejs", "javascript", "typescript", "js", "ts"].includes(fw)) {
    return EXPECTED_SHAPE.node;
  }
  if (
    [
      "python",
      "py",
      "langchain",
      "langgraph",
      "openai_agents",
      "adk",
      "google_adk",
      "crewai",
      "livekit",
    ].includes(fw)
  ) {
    return EXPECTED_SHAPE.python;
  }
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

const toolBindingTooltip = (flag, framework) => {
  if (!flag || !flag.binding || flag.binding === "bound") return "";
  const reason =
    BINDING_WORDS[flag.binding] ||
    "This tool isn't in a shape the test world can bind";
  const site = flag.path
    ? flag.line != null
      ? ` (${flag.path}:${flag.line})`
      : ` (${flag.path})`
    : "";
  return `${reason}${site}. ${expectedShapeFor(flag, framework)}`;
};

export default function ToolBindingFlag({ flag, framework }) {
  const text = toolBindingTooltip(flag, framework);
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
  framework: PropTypes.string,
};
