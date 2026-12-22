import { z } from "zod";
import {
  NODE_TYPES,
  CONDITIONAL_BRANCH_ID_RE,
  CONDITIONAL_ELSE_BRANCH_ID,
  CONDITIONAL_MAX_BRANCHES,
  CONDITIONAL_MAX_CONDITIONS_PER_BRANCH,
  CONDITIONAL_MAX_LABEL_CHARS,
  CONDITIONAL_MAX_TEMPLATE_CHARS,
  CONDITIONAL_OPERATORS,
  CONDITIONAL_TEMPLATE_FORMAT_VALUES,
} from "../../../utils/constants";
import {
  TextContent,
  ImageContent,
  PdfContent,
  AudioContent,
} from "src/sections/develop-detail/RunPrompt/common";

/**
 * Schema for a single message with proper content type validation
 */
const getMessageValidationSchema = () =>
  z
    .object({
      id: z.string().min(1),
      role: z.enum(["user", "assistant", "system"]),
      content: z.array(
        z.discriminatedUnion("type", [
          TextContent,
          ImageContent,
          PdfContent,
          AudioContent,
        ]),
      ),
    })
    .superRefine((data, ctx) => {
      // Validate that user messages have valid content
      if (data.role === "user") {
        const hasValidContent = data.content.some((item) => {
          if (item.type === "text") {
            return item.text.trim().length > 0;
          } else if (item.type === "audio_url") {
            return item.audio_url?.url?.trim() !== "";
          } else if (item.type === "pdf_url") {
            return item.pdf_url?.url?.trim() !== "";
          } else if (item.type === "image_url") {
            return item.image_url?.url?.trim()?.length > 0;
          }
          return false;
        });

        if (!hasValidContent) {
          ctx.addIssue({
            path: ["content"],
            code: z.ZodIssueCode.custom,
            message: "User prompt is required",
          });
        }
      }
    });

/**
 * Schema for model configuration
 */
const modelConfigSchema = z.object({
  model: z.string().min(1, "Please select a model"),
  modelDetail: z
    .object({
      modelName: z.string().optional(),
      logoUrl: z.string().optional(),
      providers: z.string().optional(),
      isAvailable: z.boolean().optional(),
      type: z.string().optional(),
    })
    .optional(),
  responseFormat: z.union([z.string(), z.object({}).passthrough()]).optional(),
  responseSchema: z.union([z.object({}).passthrough(), z.null()]).optional(),
  tools: z.array(z.any()).optional(),
  toolChoice: z.string().optional(),
  maxTokens: z.number().optional(),
});

/**
 * Schema for Prompt Node Form
 * @returns {z.ZodSchema} The Zod schema for prompt node form
 */
export const getPromptNodeFormSchema = () =>
  z.object({
    nodeType: z.literal(NODE_TYPES.LLM_PROMPT).optional(),
    nodeId: z.string().optional(),
    name: z
      .string()
      .min(1, "Prompt name is required")
      .max(255, "Prompt name must be 255 characters or less")
      .regex(
        /^[a-z0-9][a-z0-9_]*$/,
        "Name must be lowercase letters, numbers, and underscores only",
      )
      .trim(),
    // version: z.string().min(1, "Version is required"),
    prompt_version_id: z.string().nullable().optional().default(null),
    prompt_template_id: z.string().nullable().optional().default(null),
    outputFormat: z.string().optional().default("string"),
    templateFormat: z
      .enum(["mustache", "jinja"])
      .optional()
      .default("mustache"),
    modelConfig: modelConfigSchema,
    messages: z
      .array(getMessageValidationSchema())
      .min(1, { message: "At least one message is required" }),
  });

/**
 * Default prompt node form schema
 */
export const promptNodeFormSchema = getPromptNodeFormSchema();

/**
 * Schema for Agent Node Form
 */
export const agentNodeFormSchema = z.object({
  nodeType: z.literal(NODE_TYPES.AGENT).optional(),
  nodeId: z.string().optional(),
  name: z
    .string()
    .min(1, "Node name is required")
    .regex(
      /^[a-z][a-z0-9_]*$/,
      "Name must be lowercase letters, numbers, and underscores only",
    )
    .trim(),
  graphId: z.string().min(1, "Agent is required"),
  versionId: z.string().min(1, "Version is required"),
  inputMappings: z
    .array(
      z.object({ key: z.string(), value: z.string().nullable().optional() }),
    )
    .optional(),
});

/**
 * Schema for Eval Node Form
 */
export const evalNodeFormSchema = z.object({
  nodeType: z.literal("eval").optional(),
  nodeId: z.string().optional(),
  name: z
    .string()
    .min(1, "Node name is required")
    .regex(
      /^[a-z][a-z0-9_]*$/,
      "Name must be lowercase letters, numbers, and underscores only",
    )
    .trim(),
  evaluators: z.array(z.any()).optional(),
});

// Credentials are not stored on the node: the auth token, the password and
// credential header values may only be a single {{variable}} reference,
// filled from an input when the node runs. The server applies the same rule.
const CREDENTIAL_REFERENCE_RE = /^\s*\{\{\s*[^{}\s][^{}]*?\s*\}\}\s*$/;

export const CREDENTIAL_HEADER_NAMES = [
  "authorization",
  "proxy-authorization",
  "cookie",
  "x-api-key",
  "api-key",
  "x-auth-token",
];

export const CREDENTIAL_REFERENCE_MESSAGE =
  "Use a {{variable}} and pass the value in as an input; credentials are not stored on the node";

export function isCredentialReference(value) {
  return !value || CREDENTIAL_REFERENCE_RE.test(value);
}

/**
 * Header names whose value is a literal credential instead of a {{variable}}.
 * @param {Object} headers - header name -> value
 * @returns {string[]}
 */
export function literalCredentialHeaders(headers = {}) {
  return Object.entries(headers)
    .filter(
      ([name, value]) =>
        CREDENTIAL_HEADER_NAMES.includes(name.trim().toLowerCase()) &&
        !isCredentialReference(value),
    )
    .map(([name]) => name);
}

/**
 * Schema for HTTP Request Node Form
 */
export const httpRequestNodeFormSchema = z.object({
  nodeType: z.literal(NODE_TYPES.HTTP_REQUEST).optional(),
  nodeId: z.string().optional(),
  name: z
    .string()
    .min(1, "Node name is required")
    .regex(
      /^[a-z][a-z0-9_]*$/,
      "Name must be lowercase letters, numbers, and underscores only",
    )
    .trim(),
  method: z.enum(["GET", "POST", "PUT", "PATCH", "DELETE"]),
  url: z
    .string()
    .min(1, "URL is required")
    .regex(/^https?:\/\//, "URL must start with http:// or https://"),
  headers: z.record(z.string()).optional().default({}),
  body: z.union([z.string(), z.object({}).passthrough()]).optional(),
  authType: z.enum(["none", "bearer", "basic"]).optional().default("none"),
  authToken: z
    .string()
    .refine(isCredentialReference, CREDENTIAL_REFERENCE_MESSAGE)
    .optional()
    .default(""),
  authUsername: z.string().optional().default(""),
  authPassword: z
    .string()
    .refine(isCredentialReference, CREDENTIAL_REFERENCE_MESSAGE)
    .optional()
    .default(""),
  timeout: z.number().min(1).max(300).optional().default(30),
  retries: z.number().min(0).max(5).optional().default(0),
});

const CONDITIONAL_OPERATOR_VALUES = CONDITIONAL_OPERATORS.map((o) => o.value);

/**
 * Return true when value is empty or a single {{variable}} reference.
 * Mirrors backend conditions.single_reference without regex backtracking.
 */
export function isSingleVariableReference(value) {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  if (!trimmed) return true;
  if (!trimmed.startsWith("{{") || !trimmed.endsWith("}}")) return false;
  const inner = trimmed.slice(2, -2);
  if (inner.includes("{") || inner.includes("}")) return false;
  return inner.trim().length > 0;
}

const conditionalTemplateFormatSchema = z
  .union([z.enum(CONDITIONAL_TEMPLATE_FORMAT_VALUES), z.literal("")])
  .nullable()
  .optional();

const conditionalConditionSchema = z.object({
  left: z.string().default(""),
  operator: z.enum(CONDITIONAL_OPERATOR_VALUES).default("=="),
  right: z.union([z.string(), z.number(), z.boolean()]).optional().default(""),
  template_format: conditionalTemplateFormatSchema,
});

const conditionalBranchSchema = z
  .object({
    id: z
      .string()
      .min(1, "Branch ID is required")
      .regex(
        CONDITIONAL_BRANCH_ID_RE,
        "Branch ID must be lowercase letters, numbers, and underscores only",
      )
      .refine(
        (val) => val !== CONDITIONAL_ELSE_BRANCH_ID,
        `'${CONDITIONAL_ELSE_BRANCH_ID}' is reserved for the fallback branch`,
      ),
    label: z
      .string()
      .max(
        CONDITIONAL_MAX_LABEL_CHARS,
        `Branch label must be at most ${CONDITIONAL_MAX_LABEL_CHARS} characters`,
      )
      .optional()
      .default(""),
    logical_operator: z.enum(["and", "or"]).optional().default("and"),
    template_format: conditionalTemplateFormatSchema,
    conditions: z
      .array(conditionalConditionSchema)
      .max(
        CONDITIONAL_MAX_CONDITIONS_PER_BRANCH,
        `At most ${CONDITIONAL_MAX_CONDITIONS_PER_BRANCH} conditions per branch`,
      )
      .default([]),
  })
  .superRefine((branch, ctx) => {
    const branchFormat = CONDITIONAL_TEMPLATE_FORMAT_VALUES.includes(
      branch.template_format,
    )
      ? branch.template_format
      : null;
    (branch.conditions || []).forEach((cond, condIndex) => {
      const effectiveFormat = CONDITIONAL_TEMPLATE_FORMAT_VALUES.includes(
        cond.template_format,
      )
        ? cond.template_format
        : branchFormat;
      if (effectiveFormat) {
        if (cond.left.length > CONDITIONAL_MAX_TEMPLATE_CHARS) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: `Template must be at most ${CONDITIONAL_MAX_TEMPLATE_CHARS} characters`,
            path: ["conditions", condIndex, "left"],
          });
        }
        if (
          typeof cond.right === "string" &&
          cond.right.length > CONDITIONAL_MAX_TEMPLATE_CHARS
        ) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: `Template must be at most ${CONDITIONAL_MAX_TEMPLATE_CHARS} characters`,
            path: ["conditions", condIndex, "right"],
          });
        }
      } else if (!isSingleVariableReference(cond.left)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message:
            "Left operand must be a variable reference like {{node.output}}",
          path: ["conditions", condIndex, "left"],
        });
      }
    });
  });

/**
 * Schema for Conditional (If/Else) Node Form
 */
export const conditionalNodeFormSchema = z.object({
  nodeType: z.literal(NODE_TYPES.CONDITIONAL).optional(),
  nodeId: z.string().optional(),
  name: z
    .string()
    .min(1, "Node name is required")
    .regex(
      /^[a-z][a-z0-9_]*$/,
      "Name must be lowercase letters, numbers, and underscores only",
    )
    .trim(),
  branches: z
    .array(conditionalBranchSchema)
    .min(1, "At least one branch is required")
    .max(
      CONDITIONAL_MAX_BRANCHES,
      `At most ${CONDITIONAL_MAX_BRANCHES} branches allowed`,
    )
    .superRefine((branches, ctx) => {
      const seen = new Set();
      branches.forEach((branch, index) => {
        if (seen.has(branch.id)) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: `Duplicate branch ID '${branch.id}'`,
            path: [index, "id"],
          });
        } else {
          seen.add(branch.id);
        }
      });
    }),
});

/**
 * Get the appropriate schema based on node type
 * @param {string} nodeType - The type of node ('prompt', 'agent', 'eval', 'http_request', 'conditional')
 * @returns {z.ZodSchema} The Zod schema for the node type
 */
/**
 * Schema for Code Execution Node Form
 */
export const codeExecutionNodeFormSchema = z.object({
  nodeType: z.literal(NODE_TYPES.CODE_EXECUTION).optional(),
  nodeId: z.string().optional(),
  name: z
    .string()
    .min(1, "Node name is required")
    .regex(
      /^[a-z][a-z0-9_]*$/,
      "Name must be lowercase letters, numbers, and underscores only",
    )
    .trim(),
  language: z.enum(["python", "javascript"]).default("python"),
  code: z
    .string()
    .min(1, "Code is required")
    .max(100000, "Code must be 100,000 characters or less"),
  timeoutSeconds: z.coerce
    .number()
    .int("Timeout must be a whole number")
    .min(1, "Timeout must be at least 1 second")
    .max(300, "Timeout must be 300 seconds or less")
    .optional()
    .default(30),
});

export function getNodeFormSchema(nodeType) {
  switch (nodeType) {
    case NODE_TYPES.LLM_PROMPT:
      return getPromptNodeFormSchema();
    case NODE_TYPES.AGENT:
      return agentNodeFormSchema;
    case NODE_TYPES.HTTP_REQUEST:
      return httpRequestNodeFormSchema;
    case NODE_TYPES.CODE_EXECUTION:
      return codeExecutionNodeFormSchema;
    case NODE_TYPES.CONDITIONAL:
      return conditionalNodeFormSchema;
    case "eval":
      return evalNodeFormSchema;
    default:
      // Return a basic schema for unknown types
      return z.object({
        nodeType: z.string().optional(),
        nodeId: z.string().optional(),
        name: z
          .string()
          .min(1, "Name is required")
          .regex(
            /^[a-z][a-z0-9_]*$/,
            "Name must be lowercase letters, numbers, and underscores only",
          )
          .trim(),
      });
  }
}
