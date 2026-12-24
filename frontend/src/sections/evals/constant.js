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

// Tag definitions with icons. `match` arrays list all DB variants (mixed case, underscores, etc.)
export const EVAL_TAGS = [
  {
    value: "RED_TEAMING",
    label: "Red Teaming",
    icon: "solar:shield-warning-linear",
    match: ["RED_TEAMING", "red_teaming", "Red Teaming"],
  },
  {
    value: "RETRIEVAL_SYSTEMS",
    label: "Retrieval Systems",
    icon: "solar:database-linear",
    match: ["RETRIEVAL_SYSTEMS", "retrieval_systems", "Retrieval Systems"],
  },
  {
    value: "HARMFUL_OBJECTS",
    label: "Harmful Objects",
    icon: "solar:danger-circle-linear",
    match: ["HARMFUL_OBJECTS", "harmful_objects", "Harmful Objects"],
  },
  {
    value: "CHATBOT_BEHAVIORS",
    label: "Chatbot behaviors",
    icon: "solar:bot-linear",
    match: ["CHATBOT_BEHAVIORS", "chatbot_behaviors", "Chatbot behaviors"],
  },
  {
    value: "OUTPUT_FORMAT",
    label: "Output Format",
    icon: "solar:list-linear",
    match: ["OUTPUT_FORMAT", "output_format", "Output Format"],
  },
  {
    value: "NLP_METRICS",
    label: "NLP Metrics",
    icon: "solar:chart-2-linear",
    match: ["NLP_METRICS", "nlp_metrics", "NLP Metrics"],
  },
  {
    value: "DATA_LEAKAGE",
    label: "Data Leakage",
    icon: "solar:waterdrop-linear",
    match: ["DATA_LEAKAGE", "data_leakage", "Data Leakage"],
  },
  {
    value: "OUTPUT_VALIDATION",
    label: "Output Validation",
    icon: "solar:check-circle-linear",
    match: ["OUTPUT_VALIDATION", "output_validation", "Output Validation"],
  },
  {
    value: "IMAGE",
    label: "Image",
    icon: "solar:gallery-linear",
    match: ["IMAGE", "image", "Image"],
  },
  {
    value: "AUDIO",
    label: "Audio",
    icon: "solar:volume-loud-linear",
    match: ["AUDIO", "audio", "Audio"],
  },
  {
    value: "MEDICAL",
    label: "Medical",
    icon: "solar:medical-kit-linear",
    match: ["MEDICAL", "Medical"],
  },
  {
    value: "FINANCE",
    label: "Finance",
    icon: "solar:dollar-minimalistic-linear",
    match: ["FINANCE", "Finance"],
  },
  {
    value: "AGENTS",
    label: "Agents",
    icon: "solar:bot-linear",
    match: ["AGENTS", "Agents"],
  },
  {
    value: "SAFETY",
    label: "Safety",
    icon: "solar:shield-check-linear",
    match: ["SAFETY", "Safety"],
  },
  {
    value: "RAG",
    label: "RAG",
    icon: "solar:file-search-linear",
    match: ["RAG", "Rag"],
  },
  {
    value: "HALLUCINATION",
    label: "Hallucination",
    icon: "solar:question-circle-linear",
    match: ["HALLUCINATION", "Hallucination"],
  },
  {
    value: "CONVERSATION",
    label: "Conversation",
    icon: "solar:chat-round-line-linear",
    match: ["CONVERSATION", "Conversation", "CHAT"],
  },
  {
    value: "CODE",
    label: "Code",
    icon: "solar:code-linear",
    match: ["code", "CODE", "Code"],
  },
  {
    value: "PDF",
    label: "PDF",
    icon: "solar:file-text-linear",
    match: ["PDF", "Pdf"],
  },
  {
    value: "TEXT",
    label: "Text",
    icon: "solar:notes-linear",
    match: ["TEXT", "Text"],
  },
  {
    value: "COMPLIANCE",
    label: "Compliance",
    icon: "solar:scale-linear",
    match: ["COMPLIANCE", "compliance", "Compliance"],
  },
  {
    value: "INSURANCE",
    label: "Insurance",
    icon: "solar:umbrella-linear",
    match: ["INSURANCE", "insurance", "Insurance"],
  },
  {
    value: "SALES",
    label: "Sales",
    icon: "solar:hand-shake-linear",
    match: ["SALES", "sales", "Sales"],
  },
  {
    value: "TOOLS",
    label: "Tools",
    icon: "solar:sledgehammer-linear",
    match: ["TOOLS", "tools", "Tools"],
  },
  {
    value: "VOICE",
    label: "Voice",
    icon: "solar:microphone-linear",
    match: ["VOICE", "voice", "Voice"],
  },
  {
    value: "CUA",
    label: "Computer Use (CUA)",
    icon: "solar:monitor-linear",
    match: ["CUA", "cua", "Computer Use", "computer_use"],
  },
  {
    value: "SIMULATION",
    label: "Simulation",
    icon: "solar:routing-2-linear",
    match: ["SIMULATION", "simulation", "Simulation"],
  },
  {
    value: "SECURITY",
    label: "Security",
    icon: "solar:shield-keyhole-linear",
    match: ["SECURITY", "security", "Security"],
  },
  {
    value: "PRIVACY",
    label: "Privacy",
    icon: "solar:lock-keyhole-linear",
    match: ["PRIVACY", "privacy", "Privacy"],
  },
  {
    value: "REASONING",
    label: "Reasoning",
    icon: "solar:lightbulb-linear",
    match: ["REASONING", "reasoning", "Reasoning"],
  },
  {
    value: "MULTIMODAL",
    label: "Multimodal",
    icon: "solar:layers-linear",
    match: ["MULTIMODAL", "multimodal", "Multimodal"],
  },
  {
    value: "ADVERSARIAL",
    label: "Adversarial",
    icon: "solar:shield-cross-linear",
    match: ["ADVERSARIAL", "adversarial", "Adversarial"],
  },
];

// Lookup: any DB tag string → EVAL_TAG entry
export const TAG_LOOKUP = (() => {
  const map = {};
  EVAL_TAGS.forEach((tag) => {
    (tag.match || []).forEach((m) => {
      map[m] = tag;
    });
    map[tag.value] = tag;
    map[tag.label] = tag;
  });
  return map;
})();
