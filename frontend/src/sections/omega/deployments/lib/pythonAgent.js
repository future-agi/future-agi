// Whether a project's agent is started with Python, told from its own files.
// A server whose agents have no Python says so before a deploy (`hasPython` in
// its limits) and refuses such a project (EE pipeline/agent-programs.ts and
// builds/image-programs.ts), so the page says it when the project is chosen.
// Only what is certain counts here; the server decides about everything else.

/** Omega's launcher for Python agents: it starts the project's own .venv, or else python3. */
const LAUNCHER =
  /\/(?:studio-adapter-bridge\/dist|python-bridge)\/runtimes\.js$/;
const VENV = ".venv/bin/python";
const GRAPHS = "langgraph.json";
const MAX_CONFIG_BYTES = 256 * 1024;
const MAX_GRAPHS = 64;
const NAME = String.raw`[_\p{XID_Start}]\p{XID_Continue}*`;
const GRAPH_FILE = new RegExp(
  String.raw`^\./((?:${NAME}/)*${NAME}\.py):(?!_)${NAME}$`,
  "u",
);
const GRAPH_MODULE = new RegExp(
  String.raw`^(${NAME}(?:\.${NAME})*):(?!_)${NAME}$`,
  "u",
);

const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const inProject = (path) => path.replace(/^(?:\.\/)+/, "");

/** The command that starts the project, or [] when it names none. */
export const startCommandOf = (project) => {
  const command = isObject(project?.bridge) ? project.bridge.command : null;
  return Array.isArray(command) &&
    command.length > 0 &&
    command.every((word) => typeof word === "string")
    ? command
    : [];
};

/** The files with graphs that the project names, or []. */
export const graphFilesOf = (project) =>
  (Array.isArray(project?.foreignSources) ? project.foreignSources : [])
    .filter((source) => source?.format === "langgraph")
    .map((source) => source.path)
    .filter((path) => typeof path === "string");

/** A Python graph as Omega runs it: `./folder/file.py:graph` or `package.module:graph`, with its file in the project. */
function isPythonGraph(location, read) {
  if (typeof location !== "string") return false;
  const file = GRAPH_FILE.exec(location)?.[1];
  if (file !== undefined) return Boolean(read(file));
  const module = GRAPH_MODULE.exec(location)?.[1]?.replaceAll(".", "/");
  return (
    module !== undefined &&
    Boolean(read(`${module}.py`) ?? read(`${module}/__init__.py`))
  );
}

/**
 * Omega runs graphs only in a project without entries and without a command,
 * from one list, the project's own langgraph.json, and Python only when every
 * graph in it is Python. Beside entries or a command the list is a description.
 */
function runsPythonGraphs(project, read) {
  if (project.bridge !== undefined || project.entries?.length !== 0)
    return false;
  const files = graphFilesOf(project);
  if (files.length !== 1 || inProject(files[0]) !== GRAPHS) return false;
  const bytes = read(GRAPHS);
  if (!bytes || bytes.length > MAX_CONFIG_BYTES) return false;
  try {
    const graphs = JSON.parse(new TextDecoder().decode(bytes))?.graphs;
    const all = isObject(graphs) ? Object.values(graphs) : [];
    return (
      all.length > 0 &&
      all.length <= MAX_GRAPHS &&
      all.every((graph) =>
        isPythonGraph(isObject(graph) ? graph.path : graph, read),
      )
    );
  } catch {
    return false;
  }
}

/**
 * True when the agent of `project` (its parsed omega.studio.json) needs a
 * Python that the project does not bring. `read(path)` gives a file's bytes.
 * A sign-in in Python does not count: its Python may be named elsewhere.
 */
export function startsWithPython(project, read) {
  if (!isObject(project) || project.build?.imageDistro === "wolfi")
    return false;
  // A project with an image of its own does not run in the server's.
  if (isObject(project.bridge) && project.bridge.image !== undefined)
    return false;
  if (read(VENV)) return false;
  const [program, ...rest] = startCommandOf(project);
  if (program === "python3") return true;
  const script = rest.find((word) => !word.startsWith("-"));
  if (
    program === "omega-bridge-python" ||
    (program === "node" && LAUNCHER.test(script ?? ""))
  ) {
    const folder = inProject(String(project.bridge.cwd ?? "")).replace(
      /\/+$/,
      "",
    );
    if (!folder || folder === "." || !read(`${folder}/${VENV}`)) return true;
  }
  return runsPythonGraphs(project, read);
}

/**
 * Whether the server will refuse `project` ({ python, buildSteps }) for its
 * Python. Not where it does not say it, nor where a build step may add Python.
 */
export const pythonIsMissing = (project, { hasPython, installsPackages }) =>
  hasPython === false &&
  Boolean(project?.python) &&
  !(installsPackages === true && project.buildSteps?.length > 0);
