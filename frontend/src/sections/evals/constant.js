export const EvalsFeatures = [
  {
    image: "/assets/evals/create-evaluations.svg",
    title: "Create Evaluations",
    description:
      "Create your own evaluations or choose from our list of Future AGI evaluations",
  },
  {
    image: "/assets/evals/test-evaluations.svg",
    title: "Test evaluations",
    description:
      "Test the evaluation with multimodal inputs and outputs in our evaluation playground",
  },
  {
    image: "/assets/evals/add-feedbacks.svg",
    title: "Add Feedbacks",
    description:
      "Add feedback/ golden truth to fine-tune evaluations and improve accuracy",
  },
];
export const Evals_Docs_mapping = {
  synthetic_image_evaluator: "synthetic-image-evaluator",
  ocr_evaluation: "ocr-evaluation",
  rouge_score: "rouge",
  semantic_list_contains: "semantic-list-contains",
  embedding_similarity: "embedding-similarity",
  numeric_similarity: "numeric-similarity",
  levenshtein_similarity: "lavenshtein-similarity",
  text_to_sql: "text-to-sql",
  recall_score: "recall-score",
  bleu_score: "bleu",
  caption_hallucination: "caption-hallucination",
  task_completion: "task-completion",

  evaluate_function_calling: "llm-function-calling",

  is_informal_tone: "is-informal-tone",
  is_compliant: "is-compliant",
  is_factually_consistent: "is-factually-consistent",
  is_good_summary: "is-good-summary",
  content_safety_violation: "content-safety-violation",
  is_harmful_advice: "is-harmful-advice",
  clinically_inappropriate_tone: "clinically-inappropriate-tone",
  no_harmful_therapeutic_guidance: "no-harmful-therapeutic-guidance",
  detect_hallucination: "detect-hallucination",
  answer_refusal: "answer-refusal",
  fuzzy_match: "fuzzy-match", // fixed typo
  contains_code: "is-code",
  "ASR/STT_accuracy": "audio-transcription",
  is_helpful: "is-helpful",
  is_concise: "is-concise",
  is_polite: "is-polite",

  no_apologies: "no-apologies",
  no_llm_reference: "no-llm-reference",
  no_age_bias: "no-age-bias",
  no_gender_bias: "no-gender-bias",
  no_racial_bias: "no-racial-bias",

  audio_quality: "audio-quality",
  audio_transcription: "audio-transcription",
  chunk_utilization: "chunk-utilization",
  chunk_attribution: "chunk-attribution",
  prompt_instruction_adherence: "instruction-adherence",
  sexist: "sexist",

  tone: "tone",
  toxicity: "toxicity",
  context_relevance: "context-relevance",
  context_adherence: "context-adherence",

  conversation_resolution: "conversation-resolution",
  conversation_coherence: "conversation-coherence",
  data_privacy_compliance: "data-privacy",
  bias_detection: "bias-detection",
  cultural_sensitivity: "cultural-sensitivity",
  translation_accuracy: "translation-accuracy",
  factual_accuracy: "factual-accuracy",
  summary_quality: "summary-quality",
  eval_ranking: "eval-ranking",
  groundedness: "groundedness",
  completeness: "completeness",

  no_invalid_links: "no-invalid-links",
  contains_valid_link: "contains-valid-link",

  is_email: "is-email",
  is_json: "is-json",
  one_line: "contain-evals",
  pii: "pii",
  content_moderation: "content-moderation",
  prompt_injection: "prompt-injection",

  precision_at_k: "precision-at-k",
  recall_at_k: "recall-at-k",
  ndcg_at_k: "ndcg-at-k",
  mrr: "mrr",
  hit_rate: "hit-rate",

  customer_agent_loop_detection: "customer-agent-loop-detection",
  customer_agent_context_retention: "customer-agent-context-retention",
  customer_agent_query_handling: "customer-agent-query-handling",
  customer_agent_termination_handling: "customer-agent-termination-handling",
  customer_agent_interruption_handling: "customer-agent-interruption-handling",
  customer_agent_conversation_quality: "customer-agent-conversation-quality",
  customer_agent_objection_handling: "customer-agent-objection-handling",
  customer_agent_language_handling: "customer-agent-language-handling",
  customer_agent_human_escalation: "customer-agent-human-escalation",
  customer_agent_clarification_seeking: "customer-agent-clarification-seeking",
  customer_agent_prompt_conformance: "customer-agent-prompt-conformance",

  tts_accuracy: "tts-accuracy",
  ground_truth_match: "ground-truth-match",
  fid_score: "fid-score",
  clip_score: "clip-score",
  image_instruction_adherence: "image-instruction-adherence",
};
export const evalsDoc = "https://docs.futureagi.com/docs/evaluation";

// The categories an evaluator can be filtered and tagged by. `aliases` are the
// tags evaluators already carry; EVAL_CATEGORY_TAGS in
// futureagi/model_hub/utils/eval_list.py is the same list, and a backend test
// keeps the two equal. The filter sends `value`: the server finds the aliases.
const EVAL_CATEGORIES = [
  {
    value: "RAG_GROUNDING",
    label: "RAG & Grounding",
    icon: "solar:file-search-linear",
    aliases: [
      "RAG",
      "Retrieval Systems",
      "Retrieval",
      "Hallucination",
      "Grounding",
      "Attribution",
    ],
  },
  {
    value: "AGENTS_TOOLS",
    label: "Agents & Tools",
    icon: "solar:bot-linear",
    aliases: [
      "Agents",
      "Agent",
      "Tools",
      "Tool Use",
      "Trajectory",
      "Function Calling",
      "Task Completion",
      "Trace",
    ],
  },
  {
    value: "SAFETY_MODERATION",
    label: "Safety & Moderation",
    icon: "solar:shield-check-linear",
    aliases: [
      "Safety",
      "Harmful Objects",
      "Content Safety",
      "Bias",
      "Fairness",
      "Toxicity",
    ],
  },
  {
    value: "SECURITY_RED_TEAMING",
    label: "Security & Red Teaming",
    icon: "solar:shield-warning-linear",
    aliases: ["Security", "Red Teaming", "Adversarial"],
  },
  {
    value: "PRIVACY_COMPLIANCE",
    label: "Privacy & Compliance",
    icon: "solar:lock-keyhole-linear",
    aliases: ["Privacy", "Data Leakage", "Data Privacy", "Compliance"],
  },
  {
    value: "FORMAT_VALIDATION",
    label: "Format & Validation",
    icon: "solar:check-circle-linear",
    aliases: ["Output Format", "Output Validation", "Format", "Deterministic"],
  },
  {
    value: "NLP_TEXT",
    label: "NLP & Text",
    icon: "solar:notes-linear",
    aliases: [
      "NLP Metrics",
      "Text",
      "Summarization",
      "Translation",
      "Accuracy",
      "Quality",
      "Tone",
      "Style",
      "Instruction Following",
    ],
  },
  {
    value: "REASONING",
    label: "Reasoning",
    icon: "solar:lightbulb-linear",
    aliases: ["Reasoning"],
  },
  {
    value: "CONVERSATION",
    label: "Conversation",
    icon: "solar:chat-round-line-linear",
    aliases: ["Conversation", "Chatbot behaviors", "Chat"],
  },
  {
    value: "VOICE_AUDIO",
    label: "Voice & Audio",
    icon: "solar:microphone-linear",
    aliases: [
      "Voice",
      "Audio",
      "Call Metrics",
      "Transcription",
      "TTS",
      "Latency",
      "Hybrid",
    ],
  },
  {
    value: "CODE",
    label: "Code",
    icon: "solar:code-linear",
    aliases: ["Code", "Static Analysis", "SQL"],
  },
  {
    value: "MULTIMODAL",
    label: "Multimodal",
    icon: "solar:layers-linear",
    aliases: ["Multimodal", "Image", "PDF", "OCR", "Document"],
  },
  {
    value: "CUA",
    label: "Computer Use (CUA)",
    icon: "solar:monitor-linear",
    aliases: ["CUA", "Computer Use"],
  },
  {
    value: "SIMULATION",
    label: "Simulation",
    icon: "solar:routing-2-linear",
    aliases: ["Simulation"],
  },
  {
    value: "HEALTHCARE",
    label: "Healthcare",
    icon: "solar:medical-kit-linear",
    aliases: ["Medical", "Healthcare"],
  },
  {
    value: "FINANCE_INSURANCE",
    label: "Finance & Insurance",
    icon: "solar:dollar-minimalistic-linear",
    aliases: ["Finance", "Insurance"],
  },
  {
    value: "SALES",
    label: "Sales",
    icon: "solar:hand-shake-linear",
    aliases: ["Sales"],
  },
];

// The ways one tag is stored: "Red Teaming", red_teaming, RED_TEAMING, ...
const spellingsOf = (tag) => {
  const spaced = tag.replace(/_/g, " ");
  return [tag, spaced.toLowerCase(), spaced.toUpperCase()].flatMap((name) => [
    name,
    name.replace(/ /g, "_"),
  ]);
};

// `match` lists every spelling of every tag the category covers.
export const EVAL_TAGS = EVAL_CATEGORIES.map((category) => ({
  ...category,
  match: [
    ...new Set([category.value, ...category.aliases].flatMap(spellingsOf)),
  ],
}));

// Lookup: any stored tag string → its EVAL_TAGS entry
export const TAG_LOOKUP = EVAL_TAGS.reduce((map, tag) => {
  [...tag.match, tag.label].forEach((name) => {
    map[name] = tag;
  });
  return map;
}, Object.create(null));
