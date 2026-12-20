import { PORT_DIRECTION, PORT_KEYS } from "./constants";
import { resolveResponsePortSchema } from "../AgentBuilder/NodeDrawer/nodeFormUtils";

/**
 * Output formats the run engine accepts for an llm_prompt node. Anything
 * else (for example "json" or "json_object" from an imported prompt) is
 * rejected at run time with "Invalid output format specified".
 */
const ENGINE_TEXT_OUTPUT_FORMAT = "string";

/**
 * Value to send as `output_format` to the backend for an Agent Builder
 * prompt node.
 *
 * The node always runs as text: the engine returns the raw model text and
 * the runner parses it into JSON when the response format is JSON, a JSON
 * schema or a saved schema. So JSON output is driven by `response_format` /
 * `response_schema`, never by `output_format`, and the imported prompt's own
 * output format is kept only in the editor config.
 *
 * @returns {"string"}
 */
export function toEngineOutputFormat() {
  return ENGINE_TEXT_OUTPUT_FORMAT;
}

/**
 * Data schema for a prompt node's response output port.
 *
 * Follows the response format only: the selected schema for a saved response
 * schema, an object for JSON, otherwise a string. The engine validates each
 * output against this schema, and the node always runs as text (see
 * toEngineOutputFormat), so the output format must not change the port: an
 * object port on a node that returns text fails at run time.
 */
export function getPromptResponseDataSchema(config) {
  return resolveResponsePortSchema(config?.modelConfig);
}

export function normalizePromptOutputPorts(ports, config) {
  if (!Array.isArray(ports)) return ports;

  const responseDataSchema = getPromptResponseDataSchema(config);

  return ports.map((port) => {
    const isResponseOutput =
      port?.direction === PORT_DIRECTION.OUTPUT &&
      (port?.key === PORT_KEYS.RESPONSE || port?.display_name === "response");

    if (!isResponseOutput) return port;

    return {
      ...port,
      data_schema: responseDataSchema,
    };
  });
}
