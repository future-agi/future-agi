// The checks built into the gateway (agentcc-gateway cmd/agentcc/main.go
// registry). Each description says what the Go check actually looks at.
// A check whose `fields` include a required one does nothing until it is set
// (an empty blocklist, no allowed scripts, no topics), so the console asks
// for those settings before it turns the check on.

import { PII_REMEDIATION_FIELD } from "../../settings/guardrailChecks";

const SCRIPTS = [
  "latin",
  "cyrillic",
  "arabic",
  "han",
  "japanese",
  "korean",
  "devanagari",
  "greek",
  "hebrew",
  "thai",
];

const PII_ENTITIES = [
  "email",
  "phone",
  "ssn",
  "credit_card",
  "ipv4",
  "ipv6",
  "dob",
  "passport",
  "drivers_license",
  "iban",
  "zip_code",
  "aws_key",
  "api_key",
  "url_credentials",
  "mac_address",
  "ein",
  "mrn",
  "bitcoin",
];

const SECRET_TYPES = [
  "aws_access_key",
  "aws_secret_key",
  "github_token",
  "gitlab_token",
  "slack_token",
  "stripe_key",
  "openai_key",
  "private_key",
  "connection_string",
  "jwt",
  "password_assign",
];

const PROMPT_INJECTION_CATEGORIES = [
  "structured_role_injection",
  "instruction_override",
  "role_manipulation",
  "system_prompt_extraction",
  "delimiter_injection",
  "encoding_bypass",
];

const CONTENT_MODERATION_CATEGORIES = [
  "toxicity",
  "hate_speech",
  "violence",
  "sexual",
  "self_harm",
];

export const BUILT_IN_CHECKS = [
  {
    name: "pii-detection",
    label: "PII detection",
    description:
      "Finds emails, phone numbers, SSNs, card numbers, IBANs and other personal data.",
    fields: [
      {
        key: "entities",
        label: "PII entity types",
        type: "multiselect",
        options: PII_ENTITIES,
        helperText: "Leave empty to detect all default PII entity types.",
      },
      {
        // A rule from before this setting has no value for it, and finds what
        // it found then. A new rule starts with it.
        key: "international_formats",
        label: "Phone numbers of all countries, and IBANs with spaces",
        type: "switch",
        defaultValue: true,
        helperText:
          "On: also finds a phone number from outside the US when it starts with + and the country code, and an IBAN in groups of four. Off: phone numbers in the forms of the US and IBANs without spaces.",
      },
      PII_REMEDIATION_FIELD,
    ],
  },
  {
    name: "secret-detection",
    label: "Secret detection",
    description:
      "Finds API keys, tokens, private keys and passwords pasted into a prompt.",
    fields: [
      {
        key: "types",
        label: "Secret detector types",
        type: "multiselect",
        options: SECRET_TYPES,
        helperText: "Leave empty to detect all default secret types.",
      },
    ],
  },
  {
    name: "prompt-injection",
    label: "Prompt injection",
    description:
      "Detects instruction overrides, jailbreaks and system-prompt extraction.",
    fields: [
      {
        key: "categories",
        label: "Injection categories",
        type: "multiselect",
        options: PROMPT_INJECTION_CATEGORIES,
        helperText: "Leave empty to enable all prompt-injection categories.",
      },
      {
        key: "sensitivity",
        label: "Sensitivity",
        type: "select",
        options: ["low", "medium", "high"],
        helperText: "Optional detector sensitivity (defaults to medium).",
      },
    ],
  },
  {
    name: "content-moderation",
    label: "Content moderation",
    description:
      "Scores the prompt for hate, violence, sexual, self-harm and other harmful content.",
    fields: [
      {
        key: "categories",
        label: "Moderation categories",
        type: "multiselect",
        options: CONTENT_MODERATION_CATEGORIES,
        helperText: "Leave empty to score all default moderation categories.",
      },
    ],
  },
  {
    name: "keyword-blocklist",
    label: "Keyword blocklist",
    description: "Matches prompts that contain words or phrases you list.",
    fields: [
      {
        key: "words",
        label: "Blocked keywords",
        type: "multiline-list",
        required: true,
        placeholder: "Enter one keyword or phrase per line",
        helperText:
          "Add one keyword or phrase per line. Commas are also supported.",
      },
    ],
  },
  {
    name: "input-validation",
    label: "Input validation",
    description:
      "Enforces Go RE2 regex deny/require patterns and UTF-8 byte length limits on incoming messages.",
    requiresOneOf: [
      "deny_patterns",
      "require_patterns",
      "min_message_length",
      "max_message_length",
      "max_total_length",
    ],
    requiresOneOfReason:
      "Add at least one deny/require regex pattern or positive length limit.",
    fields: [
      {
        key: "deny_patterns",
        label: "Deny regex patterns",
        type: "line-list",
        placeholder: "(?i)ignore previous instructions\n[a-z]{2,4}-secret",
        helperText:
          "One Go RE2 regex per line. Commas are kept literal inside patterns (e.g. a{2,4}).",
      },
      {
        key: "require_patterns",
        label: "Require regex patterns",
        type: "line-list",
        placeholder: "ticket-[0-9]+",
        helperText:
          "One Go RE2 regex per line. Every listed pattern must match the request.",
      },
      {
        key: "min_message_length",
        label: "Min message length (bytes)",
        type: "number",
        min: 0,
        step: 1,
        placeholder: "0 (disabled)",
        helperText:
          "Optional positive integer in UTF-8 bytes; leave empty or 0 to disable.",
      },
      {
        key: "max_message_length",
        label: "Max message length (bytes)",
        type: "number",
        min: 0,
        step: 1,
        placeholder: "0 (disabled)",
        helperText:
          "Optional positive integer in UTF-8 bytes; leave empty or 0 to disable.",
      },
      {
        key: "max_total_length",
        label: "Max total length (bytes)",
        type: "number",
        min: 0,
        step: 1,
        placeholder: "0 (disabled)",
        helperText:
          "Optional positive integer in UTF-8 bytes across all messages; leave empty or 0 to disable.",
      },
    ],
  },
  {
    name: "topic-restriction",
    label: "Topic restriction",
    description:
      "Matches forbidden topics, or anything outside the topics you allow, by keyword.",
    requiresOneOf: ["forbidden_topics", "allowed_topics"],
    // Said beside a refused Save while both topic lists are empty.
    requiresOneOfReason: "Add at least one forbidden or allowed topic.",
    fields: [
      {
        key: "forbidden_topics",
        label: "Forbidden topics",
        type: "topic-list",
        placeholder: "Legal: lawsuit, attorney, sue",
        helperText:
          "One topic per line: a name, a colon, then its keywords. A prompt with any keyword matches.",
      },
      {
        key: "allowed_topics",
        label: "Allowed topics",
        type: "topic-list",
        placeholder: "Billing: invoice, refund, charge",
        helperText:
          "If set, a prompt must mention at least one allowed topic or it matches.",
      },
    ],
  },
  {
    // The check judges Unicode scripts, not languages; the id is unchanged.
    name: "language-detection",
    label: "Script detection",
    description:
      "Matches text written in a script you do not allow, and Latin look-alike characters.",
    fields: [
      {
        key: "allowed_scripts",
        label: "Allowed scripts",
        type: "multiselect",
        required: true,
        options: SCRIPTS,
        defaultValue: ["latin"],
        // Said beside a refused Save while no script is chosen.
        emptyReason: "Choose at least one allowed script.",
      },
    ],
  },
  {
    name: "system-prompt-protection",
    label: "System prompt protection",
    description: "Detects attempts to read out or replace the system prompt.",
  },
  {
    name: "hallucination-detection",
    label: "Hallucination detection",
    description:
      "Heuristic checks on the model's answer for claims that look made up.",
    stage: "response",
  },
  {
    name: "data-leakage-prevention",
    label: "Data leakage prevention",
    description:
      "Finds leaked data and code-injection patterns in the model's answer.",
    stage: "response",
  },
];
