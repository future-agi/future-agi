import { palette } from "src/theme/palette";

export const ATQL_LANGUAGE_ID = "traject-atql";
export const atqlThemeName = (mode) =>
  `${ATQL_LANGUAGE_ID}-${mode === "dark" ? "dark" : "light"}`;

// What the catalog lists and what autocomplete inserts. `example` is runnable
// text; `snippet` is the same text with Monaco tab stops.
export const ATQL_PREDICATES = [
  {
    label: "TRAJECTORY",
    example: "TRAJECTORY 'LLM -> TOOL(ERROR)'",
    snippet: "TRAJECTORY '${1:LLM -> TOOL(ERROR)}'",
    description:
      "Traces whose spans follow this sequence. -> is the next step, >> is any later step, and {>=2} repeats a step.",
  },
  {
    label: "MATCHES",
    example: "MATCHES 'timeout rate_limit'",
    snippet: "MATCHES '${1:timeout rate_limit}'",
    description:
      "Full-text search for any of these words. -word excludes a word and word* matches a prefix.",
  },
  {
    label: "SIMILAR_TO",
    example: "SIMILAR_TO 'agent repeats the same tool call' TOP 20",
    snippet: "SIMILAR_TO '${1:agent repeats the same tool call}' TOP ${2:20}",
    description: "The TOP closest spans to this description.",
  },
];

export const ATQL_FUNCTIONS = [
  {
    label: "SEARCH_TEXT",
    example: "SEARCH_TEXT('connection refused')",
    snippet: "SEARCH_TEXT('${1:connection refused}')",
    description:
      "True when prompts, outputs, tool calls or errors contain this phrase.",
  },
  {
    label: "ANY_ATTR_CONTAINS",
    example: "ANY_ATTR_CONTAINS('429')",
    snippet: "ANY_ATTR_CONTAINS('${1:429}')",
    description: "True when any span attribute contains this text.",
  },
  {
    label: "BM25_SCORE",
    example: "BM25_SCORE('timeout')",
    snippet: "BM25_SCORE('${1:timeout}')",
    description: "Text relevance score, for ordering MATCHES results.",
  },
  {
    label: "PASS_AT_K",
    example: "PASS_AT_K(passed, 3)",
    snippet: "PASS_AT_K(${1:passed}, ${2:3})",
    description: "Chance that at least one of k attempts passes.",
  },
  {
    label: "PASS_POW_K",
    example: "PASS_POW_K(passed, 3)",
    snippet: "PASS_POW_K(${1:passed}, ${2:3})",
    description: "Chance that all k attempts pass.",
  },
];

export const ATQL_COMMANDS = [
  {
    label: "SHOW TREE",
    snippet: "SHOW TREE '${1:trace_id}'",
    description: "The span tree of one trace.",
  },
  {
    label: "DIFF TRAJECTORIES",
    snippet: "DIFF TRAJECTORIES '${1:trace_a}' VS '${2:trace_b}'",
    description: "Where two traces diverge, step by step.",
  },
  {
    label: "ANALYZE VOICE",
    snippet: "ANALYZE VOICE '${1:session_id}'",
    description: "Turn latency and interruptions of one voice session.",
  },
  {
    label: "CLUSTER",
    snippet: "CLUSTER ${1|FAILURES,SPANS,TRACES,USERS,SESSIONS|} K = ${2:5}",
    description: "Groups similar failures, spans, traces, users or sessions.",
  },
];

export const CLUSTER_TARGETS = [
  "FAILURES",
  "SPANS",
  "TRACES",
  "USERS",
  "SESSIONS",
];

// The step kinds and statuses a TRAJECTORY pattern understands. TrajectDB reads
// an unknown kind as CUSTOM without an error, so a known one is highlighted.
export const TRAJECTORY_KINDS = [
  "ANY",
  "AGENT",
  "LLM",
  "TOOL",
  "MCP",
  "RETRIEVER",
  "EMBEDDING",
  "GUARDRAIL",
  "EVALUATOR",
  "CHAIN",
  "HANDOFF",
  "CHECKPOINT",
  "CUSTOM",
];
export const TRAJECTORY_STATUSES = ["OK", "ERROR", "UNSET"];

export const atqlLanguage = {
  defaultToken: "",
  // Shared tokens keep the SQL editor's colours; ATQL ones add their own.
  tokenPostfix: ".sql",
  ignoreCase: true,
  brackets: [
    { open: "[", close: "]", token: "delimiter.square" },
    { open: "(", close: ")", token: "delimiter.parenthesis" },
  ],
  atqlKeywords: [
    "TRAJECTORY",
    "MATCHES",
    "SIMILAR_TO",
    "TOP",
    "SHOW",
    "TREE",
    "DIFF",
    "TRAJECTORIES",
    "VS",
    "ANALYZE",
    "VOICE",
    "CLUSTER",
    "FAILURES",
  ],
  atqlFunctions: [
    ...ATQL_FUNCTIONS.map(({ label }) => label),
    "COSINE_DISTANCE",
    "L2_DISTANCE",
    "DOT_PRODUCT",
    "RRF",
    "MERKLE_LCA",
    "MERKLE_PREFIX_SHARE",
  ],
  keywords:
    "SELECT FROM WHERE GROUP ORDER BY HAVING LIMIT OFFSET JOIN LEFT RIGHT FULL INNER OUTER CROSS ON USING AS AND OR NOT IS NULL IN BETWEEN LIKE ILIKE EXISTS DISTINCT ASC DESC WITH UNION ALL INTERSECT EXCEPT OVER PARTITION ROWS RANGE CASE WHEN THEN ELSE END CAST INTERVAL TRUE FALSE".split(
      " ",
    ),
  builtins:
    "COUNT COUNTIF SUM SUMIF AVG AVGIF MIN MAX ANY ARGMIN ARGMAX UNIQ UNIQEXACT MEDIAN QUANTILE ROUND ABS FLOOR CEIL COALESCE IFNULL NULLIF IF MULTIIF LOWER UPPER LENGTH SUBSTRING CONCAT REPLACE POSITION TOSTRING TODATE TODATETIME TOSTARTOFHOUR TOSTARTOFDAY TOSTARTOFINTERVAL DATEDIFF NOW ROW_NUMBER RANK DENSE_RANK LAG LEAD".split(
      " ",
    ),
  trajectoryKinds: TRAJECTORY_KINDS,
  trajectoryStatuses: TRAJECTORY_STATUSES,
  tokenizer: {
    root: [
      { include: "@whitespace" },
      [
        /(TRAJECTORY)(\s*)(')/,
        ["keyword.atql", "white", { token: "string", next: "@trajectory" }],
      ],
      // Only here are dataset names such as spans part of the command.
      [
        /(CLUSTER)(\s+)(FAILURES|SPANS|TRACES|USERS|SESSIONS)\b/,
        ["keyword.atql", "white", "keyword.atql"],
      ],
      [/'/, { token: "string", next: "@string" }],
      [/`/, { token: "identifier.quote", next: "@backtick" }],
      [/"/, { token: "identifier.quote", next: "@doubleQuote" }],
      [/\d+(?:\.\d+)?(?:e[-+]?\d+)?/, "number"],
      [
        /[a-z_][\w$]*/,
        {
          cases: {
            "@atqlKeywords": "keyword.atql",
            "@atqlFunctions": "predefined.atql",
            "@keywords": "keyword",
            "@builtins": "predefined",
            "@default": "identifier",
          },
        },
      ],
      [/[;,.]/, "delimiter"],
      [/[()[\]]/, "@brackets"],
      [/[<>=!|]{1,2}|[-+*/%]/, "operator"],
    ],
    whitespace: [
      [/\s+/, "white"],
      [/--.*$/, "comment"],
      [/\/\*/, { token: "comment.quote", next: "@comment" }],
    ],
    comment: [
      [/[^*/]+/, "comment"],
      [/\*\//, { token: "comment.quote", next: "@pop" }],
      [/./, "comment"],
    ],
    string: [
      [/[^'\\]+/, "string"],
      [/\\./, "string"],
      [/''/, "string"],
      [/'/, { token: "string", next: "@pop" }],
    ],
    trajectory: [
      [/''/, "string"],
      [/'/, { token: "string", next: "@pop" }],
      [/->|>>/, "operator.trajectory"],
      [/\{\s*(?:>=|==)?\s*\d+\s*\}/, "operator.trajectory"],
      // A hyphen belongs to a name unless it starts the next -> operator.
      [
        /[a-z_](?:[\w.]|-(?!>))*/,
        {
          cases: {
            "@trajectoryKinds": "type.trajectory",
            "@trajectoryStatuses": "keyword.trajectory",
            "@default": "string",
          },
        },
      ],
      [/\*/, "type.trajectory"],
      [/./, "string"],
    ],
    backtick: [
      [/[^`]+/, "identifier"],
      [/``/, "identifier"],
      [/`/, { token: "identifier.quote", next: "@pop" }],
    ],
    doubleQuote: [
      [/[^"]+/, "identifier"],
      [/""/, "identifier"],
      [/"/, { token: "identifier.quote", next: "@pop" }],
    ],
  },
};

const PAIRS = [
  { open: "(", close: ")" },
  { open: "[", close: "]" },
  { open: "'", close: "'" },
  { open: '"', close: '"' },
  { open: "`", close: "`" },
];

const themeRules = (mode) => {
  const { accent } = palette(mode);
  // Monaco takes hex colours without the leading "#".
  const agent = accent.agent.slice(1);
  const operator = accent.info.slice(1);
  return [
    { token: "keyword.atql", foreground: agent, fontStyle: "bold" },
    { token: "predefined.atql", foreground: agent },
    { token: "type.trajectory", foreground: agent },
    { token: "keyword.trajectory", foreground: agent },
    { token: "operator.trajectory", foreground: operator, fontStyle: "bold" },
  ];
};

// Monaco's language and theme registries are global and live as long as the
// tab, so a second editor mount must not register the language again.
export function registerAtqlLanguage(monaco) {
  if (monaco.languages.getLanguages().some(({ id }) => id === ATQL_LANGUAGE_ID))
    return;
  monaco.languages.register({ id: ATQL_LANGUAGE_ID });
  monaco.languages.setMonarchTokensProvider(ATQL_LANGUAGE_ID, atqlLanguage);
  monaco.languages.setLanguageConfiguration(ATQL_LANGUAGE_ID, {
    comments: { lineComment: "--", blockComment: ["/*", "*/"] },
    brackets: [
      ["(", ")"],
      ["[", "]"],
    ],
    autoClosingPairs: PAIRS,
    surroundingPairs: PAIRS,
  });
  for (const mode of ["light", "dark"]) {
    monaco.editor.defineTheme(atqlThemeName(mode), {
      base: mode === "dark" ? "vs-dark" : "vs",
      inherit: true,
      rules: themeRules(mode),
      colors: {},
    });
  }
}
