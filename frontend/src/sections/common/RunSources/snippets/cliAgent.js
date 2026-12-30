// The file `fagi eval run <file>:target` runs (CI and Start it offer it): the
// framework's own example (runLocal.js) with a `target(row)` that calls it, the
// way the full runner does. The CLI takes a Python function that gets one row
// and returns the answer, not a framework object. Pure.
import { agentExampleStep } from "./runLocal";
import { codeLit, shortIds } from "./sdkShort";

const word = (name) => new RegExp(`\\b${name}\\b`, "g");

/** Whether the CLI can run this entry's agent (it runs Python only). */
export const cliRuns = (entry) =>
  entry?.kind !== "harness" &&
  (entry?.languages ?? ["python"]).includes("python");

/** `agent.py:target`, `crew.py:target`: the entry's own file name. */
export function cliTargetOf(entry) {
  const spec = String(entry?.agent?.spec ?? "");
  return `${/\.py:/.test(spec) ? spec.split(":")[0] : "agent.py"}:target`;
}

/** @returns {{fileName: string, target: string, text: string}} */
export function cliAgentFile({ entry, ids = {} } = {}) {
  const target = cliTargetOf(entry);
  const [fileName] = target.split(":");
  const column = codeLit(shortIds(ids).inputColumn);
  const agent = entry?.agent ?? {};
  const name = String(agent.spec ?? "").split(":")[1];
  const doc = '    """One dataset row in, its answer out."""';
  if (!agent.call || !name || name === "target")
    return {
      fileName,
      target,
      text: [
        `INPUT_COLUMN = ${column}`,
        "",
        "",
        "def target(row):",
        doc,
        "    # call your own agent here",
        '    return f"Echo: {row[INPUT_COLUMN]}"',
        "",
      ].join("\n"),
    };
  const example = agentExampleStep({
    entry,
    lang: "python",
    ids,
    scriptName: "fagi eval run",
  }).code.replace(
    / · fagi eval run imports `\w+` from here/,
    " · your agent, and the function fagi calls once per row",
  );
  const call = agent.var
    ? agent.call.replace(word(agent.var), name)
    : agent.call;
  return {
    fileName,
    target,
    text: [
      ...(agent.imports ?? []),
      example.trimEnd(),
      "",
      "",
      ...(agent.helper ? [...agent.helper, "", ""] : []),
      "def target(row):",
      doc,
      `    text = str(row[${column}])`,
      `    out = ${call}`,
      `    return ${agent.output ?? "out"}`,
      "",
    ].join("\n"),
  };
}
