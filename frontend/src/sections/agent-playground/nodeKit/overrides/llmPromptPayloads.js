// llm_prompt override: its state lives in `prompt_template`, not `config`.
// Moved here unchanged from versionPayloadUtils / useAddNodeOptimistic /
// usePartialNodeUpdate so every llm_prompt payload has one owner.
import {
  normalizeResponseFormat,
  resolveResponseSchema,
  resolveResponseFormatForApi,
} from "../../AgentBuilder/NodeDrawer/nodeFormUtils";
import { buildPatchPayload as buildPromptPatchPayload } from "../../AgentBuilder/NodeDrawer/forms/promptNodeFormUtils";
import { PORT_DIRECTION } from "../../utils/constants";
import {
  normalizePromptOutputPorts,
  toEngineOutputFormat,
} from "../../utils/promptPortUtils";
import { mapApiPort } from "../ports";

/**
 * Transform backend prompt_template (API schema) → form config (Zustand).
 * API shape:   { model: "gpt-4", messages: [{ role, content: "string" }], responseFormat: "string", ... }
 * Form shape:  { modelConfig: { model, ... }, messages: [{ id, role, content: [{type,text}] }] }
 */
function transformConfigFromApi(apiConfig) {
  if (!apiConfig || Object.keys(apiConfig).length === 0) return {};

  return {
    outputFormat: apiConfig.outputFormat || apiConfig.output_format || "string",
    templateFormat:
      apiConfig.templateFormat || apiConfig.template_format || "mustache",
    modelConfig: {
      model: apiConfig.model || "",
      modelDetail: apiConfig.modelDetail || {
        modelName: apiConfig.model || "",
        logoUrl: "",
        providers: "",
        isAvailable: false,
      },
      responseFormat: normalizeResponseFormat(apiConfig.response_format),
      responseSchema: resolveResponseSchema(
        apiConfig.response_format,
        apiConfig.response_schema,
      ),
      toolChoice: apiConfig.tool_choice || "auto",
      tools: apiConfig.tools || [],
    },
    messages: (() => {
      const msgs = (apiConfig.messages || []).map((m, idx) => ({
        id: `msg-${idx}`,
        role: m.role,
        content:
          typeof m.content === "string"
            ? [{ type: "text", text: m.content }]
            : m.content || [{ type: "text", text: "" }],
      }));
      if (!msgs.some((m) => m.role === "system")) {
        msgs.unshift({
          id: "msg-sys",
          role: "system",
          content: [{ type: "text", text: "" }],
        });
      }
      return msgs;
    })(),
  };
}

/**
 * Build prompt_template object for the API from store config shape.
 * @param {Object} formConfig - node.data.config from Zustand store
 * @returns {Object|null} PromptTemplateDataSerializer-shaped object
 */
function buildPromptTemplateForApi(formConfig) {
  if (!formConfig || Object.keys(formConfig).length === 0) return null;

  const model = formConfig.modelConfig?.model || null;

  const messages = (formConfig.messages || []).map((m) => ({
    id: m.id,
    role: m.role,
    content: Array.isArray(m.content)
      ? m.content
      : [{ type: "text", text: m.content || "" }],
  }));

  const configuration = formConfig.payload?.promptConfig?.[0]?.configuration;
  const responseSchema = resolveResponseSchema(
    formConfig.modelConfig?.responseFormat ??
      configuration?.responseFormat ??
      configuration?.response_format,
    formConfig.modelConfig?.responseSchema ??
      configuration?.responseSchema ??
      configuration?.response_schema,
  );

  if (!model && messages.length === 0) return null;

  return {
    prompt_template_id: formConfig.prompt_template_id || null,
    prompt_version_id: formConfig.prompt_version_id || null,
    messages,
    model,
    model_detail: formConfig.modelConfig?.modelDetail || null,
    response_format: formConfig.modelConfig?.responseFormat
      ? resolveResponseFormatForApi(formConfig.modelConfig)
      : configuration?.responseFormat ||
        configuration?.response_format ||
        "text",
    response_schema: responseSchema ?? null,
    // Always a value the engine accepts; see toEngineOutputFormat.
    output_format: toEngineOutputFormat(),
    temperature: configuration?.temperature ?? null,
    max_tokens: configuration?.maxTokens ?? configuration?.max_tokens ?? null,
    top_p: configuration?.topP ?? configuration?.top_p ?? null,
    frequency_penalty:
      configuration?.frequency_penalty ??
      configuration?.frequencyPenalty ??
      null,
    presence_penalty:
      configuration?.presence_penalty ?? configuration?.presencePenalty ?? null,
    tools: configuration?.tools ?? formConfig.modelConfig?.tools ?? [],
    tool_choice:
      configuration?.toolChoice ??
      configuration?.tool_choice ??
      formConfig.modelConfig?.toolChoice ??
      "",
    template_format:
      configuration?.templateFormat ||
      configuration?.template_format ||
      formConfig.templateFormat ||
      "mustache",
    save_prompt_version: false,
  };
}

/** Snapshot (create-version) fields of an llm_prompt node. */
function buildSnapshotFields(node) {
  const fields = { node_template_id: node.data?.node_template_id || null };
  // Merge transient _initialConfig (imported prompt data) over saved config
  // so the full prompt content is included in the API payload.
  const effectiveConfig = node.data?._initialConfig
    ? { ...node.data?.config, ...node.data._initialConfig }
    : node.data?.config;
  fields.prompt_template = buildPromptTemplateForApi(effectiveConfig);

  const atomicOutputPorts = normalizePromptOutputPorts(
    (node.data?.ports || []).filter(
      (p) => p.direction === PORT_DIRECTION.OUTPUT,
    ),
    effectiveConfig,
  );
  if (atomicOutputPorts.length > 0) {
    fields.ports = atomicOutputPorts.map((port) => ({
      id: port.id || port.temp_id,
      key: port.key,
      display_name: port.display_name,
      direction: port.direction,
      data_schema: port.data_schema || port.dataSchema || {},
      ...(port.ref_port_id && { ref_port_id: port.ref_port_id }),
    }));
  }
  return fields;
}

/** Store `data` (minus label) of an llm_prompt node read from the API. */
function parseNodeData(node) {
  const promptTemplate = node.promptTemplate || node.prompt_template;
  // For atomic nodes, read LLM config from promptTemplate (not config)
  const formConfig = !promptTemplate
    ? null
    : transformConfigFromApi(promptTemplate);

  return {
    ports: (node.ports || []).map(mapApiPort),
    node_template_id: node.nodeTemplateId ?? node.node_template_id ?? null,
    prompt_template_id:
      promptTemplate?.promptTemplateId ??
      promptTemplate?.prompt_template_id ??
      null,
    prompt_version_id:
      promptTemplate?.promptVersionId ??
      promptTemplate?.prompt_version_id ??
      null,
    config: {
      ...formConfig,
      prompt_template_id:
        promptTemplate?.promptTemplateId ??
        promptTemplate?.prompt_template_id ??
        null,
      prompt_version_id:
        promptTemplate?.promptVersionId ??
        promptTemplate?.prompt_version_id ??
        null,
      payload: {
        ...formConfig?.payload,
        promptConfig: [
          {
            configuration: {
              ...(promptTemplate || {}),
              responseFormat: promptTemplate?.response_format,
            },
          },
        ],
      },
    },
  };
}

/** Extra POST /nodes/ fields of a new llm_prompt node. */
function buildCreateFields(config) {
  if (config?.messages?.length) {
    return {
      prompt_template: buildPromptPatchPayload({ config }, config)
        .prompt_template,
    };
  }
  return {
    prompt_template: {
      prompt_template_id: config?.prompt_template_id ?? null,
      prompt_version_id: config?.prompt_version_id ?? null,
      template_format: config?.templateFormat ?? null,
      response_format: resolveResponseFormatForApi(config?.modelConfig),
      messages: [
        {
          id: crypto.randomUUID(),
          role: "system",
          content: [{ type: "text", text: "" }],
        },
        {
          id: crypto.randomUUID(),
          role: "user",
          content: [{ type: "text", text: "" }],
        },
      ],
    },
  };
}

export const llmPromptPayloads = {
  buildCreateFields,
  buildPatchPayload: (updateData, node) =>
    buildPromptPatchPayload(updateData, node?.data?.config),
  buildSnapshotFields,
  parseNodeData,
};
