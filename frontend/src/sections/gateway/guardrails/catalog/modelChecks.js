export const MODEL_GUARDRAIL_CHECKS = [
  {
    name: "futureagi-eval",
    label: "Future AGI Eval",
    icon: "__futureagi__",
    provider: "futureagi",
    description: "Future AGI evaluation models (toxicity, bias, injection)",
    hideConfidence: true,
    fields: [
      {
        key: "eval_ids",
        label: "Protect templates",
        type: "async-multiselect",
        required: true,
        fetchKey: "protectTemplates",
      },
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "secret_key",
        label: "Secret key",
        type: "password",
        required: true,
      },
      // No defaultValue: an empty Base URL means "this platform", which is
      // what gets the org's keys injected. A filled-in api.futureagi.com
      // would be saved and point self-hosted installs at the cloud. Saves
      // accept only this platform's own API URL or https://api.futureagi.com.
      {
        key: "base_url",
        label: "Base URL",
        type: "text",
        placeholder: "Leave empty to use this platform",
        helperText:
          "Leave empty to use this platform. Otherwise only this platform's own API URL or https://api.futureagi.com is accepted.",
      },
    ],
  },
  {
    name: "llama-guard",
    label: "Llama Guard",
    icon: "solar:shield-linear",
    provider: "llama_guard",
    description: "Meta Llama Guard content safety classification",
    fields: [
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        required: true,
        placeholder: "https://api.together.xyz/v1/chat/completions",
      },
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "model",
        label: "Model",
        type: "text",
        defaultValue: "meta-llama/Llama-Guard-3-8B",
      },
    ],
  },
  {
    name: "azure-content-safety",
    label: "Azure Content Safety",
    icon: "solar:cloud-check-linear",
    provider: "azure_content_safety",
    description: "Hate, violence, sexual, self-harm severity scoring",
    fields: [
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        required: true,
        placeholder: "https://<resource>.cognitiveservices.azure.com",
      },
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "categories",
        label: "Categories",
        type: "multiselect",
        options: ["Hate", "Violence", "SelfHarm", "Sexual"],
        defaultValue: ["Hate", "Violence", "SelfHarm", "Sexual"],
      },
      {
        key: "severity_threshold",
        label: "Severity threshold (0-6)",
        type: "number",
        min: 0,
        max: 6,
        defaultValue: 2,
      },
    ],
  },
  {
    name: "presidio-pii",
    label: "Presidio PII",
    icon: "solar:shield-user-linear",
    provider: "presidio",
    hideConfidence: true,
    description: "AI-powered PII detection via Microsoft Presidio",
    fields: [
      // No defaultValue: Presidio runs on the customer's own host, and the
      // gateway's address on its own machine is not one settings may name.
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        required: true,
        placeholder: "https://presidio.example.com",
      },
      {
        key: "language",
        label: "Language",
        type: "select",
        options: ["en", "es", "fr", "de", "it", "pt", "nl", "ja", "zh"],
        defaultValue: "en",
      },
      {
        key: "score_threshold",
        label: "Score threshold (0-1)",
        type: "number",
        min: 0,
        max: 1,
        step: 0.05,
        defaultValue: 0.5,
      },
    ],
  },
  {
    name: "lakera-guard",
    label: "Lakera Guard",
    icon: "solar:shield-linear",
    provider: "lakera",
    description: "Prompt injection & jailbreak detection",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://api.lakera.ai/v2/guard",
      },
      {
        key: "project_id",
        label: "Project ID",
        type: "text",
        placeholder: "Optional Lakera project ID",
        helperText:
          "Screens with this project's policy. Empty uses Lakera's default policy.",
      },
      {
        key: "categories",
        label: "Categories",
        type: "multiselect",
        options: ["prompt_attack", "moderated_content", "pii", "unknown_links"],
        defaultValue: ["prompt_attack", "moderated_content"],
        // v1 names in checks saved before these options; the gateway maps them
        // the same way (lakeraLegacyCategories).
        aliases: {
          prompt_injection: "prompt_attack",
          jailbreak: "prompt_attack",
          harmful_content: "moderated_content",
        },
        helperText:
          "Only these Lakera detector groups can block. Clear all to enforce every detector in the project's policy.",
      },
    ],
  },
  {
    name: "bedrock-guardrails",
    label: "AWS Bedrock Guardrails",
    icon: "solar:cloud-linear",
    provider: "bedrock_guardrails",
    description: "AWS-managed guardrail policies",
    fields: [
      {
        key: "guardrail_id",
        label: "Guardrail ID",
        type: "text",
        required: true,
      },
      {
        key: "guardrail_version",
        label: "Version",
        type: "text",
        defaultValue: "DRAFT",
      },
      {
        key: "region",
        label: "Region",
        type: "select",
        options: [
          "us-east-1",
          "us-west-2",
          "eu-west-1",
          "eu-central-1",
          "ap-southeast-1",
          "ap-northeast-1",
        ],
        defaultValue: "us-east-1",
      },
      {
        key: "access_key",
        label: "Access key",
        type: "password",
        required: true,
      },
      {
        key: "secret_key",
        label: "Secret key",
        type: "password",
        required: true,
      },
    ],
  },
  {
    name: "hiddenlayer-guard",
    label: "HiddenLayer",
    icon: "solar:shield-keyhole-linear",
    provider: "hiddenlayer",
    description:
      "AI model security — adversarial attack & prompt injection detection",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://api.hiddenlayer.ai/api/v2/submit/text",
      },
      {
        key: "model_id",
        label: "Model ID",
        type: "text",
        placeholder: "Optional model ID for targeted scanning",
      },
    ],
  },
  {
    name: "aporia-guard",
    label: "Aporia Guardrails",
    icon: "solar:shield-check-linear",
    provider: "aporia",
    description: "Checks the request with your Aporia project's guardrails",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://gr-prd.aporia.com",
      },
      {
        key: "project_id",
        label: "Project ID",
        type: "text",
        required: true,
      },
      // No "Policies": the gateway never sent the selection, only the
      // request text to the project, and an org's check reads the request
      // only, so answer policies (hallucination, RAG validation) could not
      // apply.
    ],
  },
  {
    name: "pangea-guard",
    label: "Pangea AI Guard",
    icon: "solar:shield-linear",
    provider: "pangea",
    description: "Prompt injection, PII redaction, malware scanning",
    fields: [
      {
        key: "token",
        label: "Pangea token",
        type: "password",
        required: true,
      },
      {
        key: "domain",
        label: "Domain",
        type: "text",
        required: true,
        placeholder: "aws.us.pangea.cloud",
      },
      {
        key: "services",
        label: "Services",
        type: "multiselect",
        options: ["ai_guard", "redact", "malware", "domain_intel"],
        defaultValue: ["ai_guard"],
      },
    ],
  },
  {
    name: "dynamoai-guard",
    label: "DynamoAI Guard",
    icon: "solar:shield-linear",
    provider: "dynamoai",
    description: "DynamoGuard policy-based content moderation",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://api.dynamofl.com/moderation/analyze",
      },
      {
        key: "policy_ids",
        label: "Policy IDs",
        type: "text",
        placeholder: "Comma-separated policy IDs",
        required: true,
      },
      {
        key: "model_id",
        label: "Model ID",
        type: "text",
        placeholder: "Optional DynamoGuard model ID",
      },
      // No text type: an org's check reads the request only, so the text it
      // sends is model input (MODEL_INPUT, the gateway's default).
    ],
  },
  {
    name: "enkrypt-guard",
    label: "Enkrypt AI",
    icon: "solar:shield-keyhole-linear",
    provider: "enkrypt",
    description:
      "Toxicity, PII, injection attack, bias & content policy detection",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://api.enkryptai.com/guardrails/detect",
      },
      {
        key: "checks",
        label: "Detectors",
        type: "multiselect",
        options: [
          "toxicity",
          "nsfw",
          "pii",
          "injection_attack",
          "bias",
          "keyword_detector",
          "policy_violation",
          "topic_detector",
          "sponge_attack",
        ],
        defaultValue: ["toxicity", "injection_attack"],
      },
    ],
  },
  {
    name: "ibm-ai-detector",
    label: "IBM Granite Guardian",
    icon: "solar:shield-linear",
    provider: "ibm_ai",
    description: "IBM watsonx Granite Guardian — risk detection via chat model",
    fields: [
      {
        key: "api_key",
        label: "API key (bearer token)",
        type: "password",
        required: true,
      },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://us-south.ml.cloud.ibm.com/ml/v1/text/chat",
      },
      { key: "project_id", label: "Project ID", type: "text", required: true },
      {
        key: "model_id",
        label: "Model ID",
        type: "text",
        defaultValue: "ibm/granite-guardian-3-8b",
      },
      {
        key: "criteria_id",
        label: "Risk criteria",
        type: "select",
        options: [
          "harm",
          "jailbreak",
          "social_bias",
          "violence",
          "profanity",
          "sexual_content",
          "unethical_behavior",
          // No "groundedness": it judges a response against its context, and
          // an org's check reads the request only.
        ],
        defaultValue: "harm",
      },
      {
        key: "version",
        label: "API version",
        type: "text",
        defaultValue: "2024-03-14",
      },
    ],
  },
  {
    name: "grayswan-guard",
    label: "GraySwan Cygnal",
    icon: "solar:shield-warning-linear",
    provider: "grayswan",
    description: "AI risk monitoring with custom policies & reasoning modes",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://api.grayswan.ai/cygnal/monitor",
      },
      {
        key: "policy_id",
        label: "Policy ID",
        type: "text",
        placeholder: "Optional custom policy ID",
      },
      {
        key: "reasoning_mode",
        label: "Reasoning mode",
        type: "select",
        options: ["off", "hybrid", "thinking"],
        defaultValue: "off",
      },
    ],
  },
  {
    name: "lasso-guard",
    label: "Lasso Security",
    icon: "solar:shield-user-linear",
    provider: "lasso",
    description: "Content moderation, jailbreak detection & PII masking",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "endpoint",
        label: "Endpoint URL",
        type: "text",
        defaultValue: "https://server.lasso.security/gateway/v3",
      },
      {
        key: "user_id",
        label: "User ID",
        type: "text",
        placeholder: "Optional user identifier",
      },
      {
        key: "conversation_id",
        label: "Conversation ID",
        type: "text",
        placeholder: "Optional conversation identifier",
      },
    ],
  },
  {
    name: "crowdstrike-aidr",
    label: "CrowdStrike AIDR",
    icon: "solar:shield-linear",
    provider: "crowdstrike",
    description: "AI threat detection and response",
    fields: [
      {
        key: "client_id",
        label: "Client ID",
        type: "password",
        required: true,
      },
      {
        key: "client_secret",
        label: "Client secret",
        type: "password",
        required: true,
      },
      {
        key: "base_url",
        label: "Base URL",
        type: "text",
        defaultValue: "https://api.crowdstrike.com",
      },
      {
        key: "severity_threshold",
        label: "Severity threshold (1-5)",
        type: "number",
        min: 1,
        max: 5,
        defaultValue: 3,
      },
    ],
  },
  {
    name: "zscaler-guard",
    label: "Zscaler AI Guard",
    icon: "solar:shield-network-linear",
    provider: "zscaler",
    description: "Zero Trust DLP & threat detection for LLM traffic",
    fields: [
      { key: "api_key", label: "API key", type: "password", required: true },
      {
        key: "cloud",
        label: "Cloud",
        type: "select",
        options: [
          "zscaler.net",
          "zscalerone.net",
          "zscalertwo.net",
          "zscalerthree.net",
        ],
        defaultValue: "zscaler.net",
      },
      {
        key: "tenant_id",
        label: "Tenant ID",
        type: "text",
        required: true,
      },
      {
        key: "dlp_profiles",
        label: "DLP profile IDs",
        type: "text",
        placeholder: "Comma-separated profile IDs",
      },
    ],
  },
  {
    name: "tool-permissions",
    label: "Tool permissions",
    icon: "solar:toolbox-linear",
    provider: "tool_permission",
    description: "Control which tools/functions an LLM can call",
    fields: [
      {
        key: "mode",
        label: "Mode",
        type: "select",
        options: ["allowlist", "denylist", "audit"],
        defaultValue: "denylist",
      },
      {
        key: "tools",
        label: "Tool patterns",
        type: "text",
        required: true,
        placeholder: "Comma-separated tool patterns, e.g. file_*, db_write",
      },
      // No "Apply To": an org's check reads the request only, so it checks
      // the tools the request offers and never the model's tool calls.
    ],
  },
  {
    name: "mcp-security",
    label: "MCP security",
    icon: "solar:shield-network-linear",
    provider: "mcp_security",
    description:
      "Checks the tool definitions and tool calls a request carries.",
    fields: [
      {
        key: "blocked_tools",
        label: "Blocked tools",
        type: "text",
        placeholder: "Comma-separated tool names to block",
      },
      {
        key: "validate_inputs",
        label: "Validate inputs",
        type: "select",
        options: ["true", "false"],
        defaultValue: "true",
      },
      // No "Validate Outputs": an org's check reads the request only, so it
      // never sees the model's tool calls.
      {
        key: "max_calls_per_request",
        label: "Max calls per request",
        type: "number",
        min: 1,
        max: 100,
        defaultValue: 10,
      },
    ],
  },
];
