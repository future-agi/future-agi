# Agent benchmark: formats and shared functions

Version 1. Used by `judge/` (agent evals), `chat/` (Falcon chat) and the sealed sets, which live outside the repository.
A field may be added. A field that exists here keeps its name and meaning.

Every file is JSONL in UTF-8, one object per line.

## 1. Case

| Field | Type | Meaning |
|---|---|---|
| `id` | string | unique in the file, stable. Starts with `judge-` or `chat-` |
| `kind` | `"judge"` or `"chat"` | |
| `stratum` | string | the part of the set it belongs to, for example `deep_evidence` or `chat_counts` |
| `inputs` | object | everything the arm may see, see 1.1 and 1.2 |
| `truth` | object | the right answer, see 1.3. Never shown to an arm |
| `licence` | string | SPDX name of the source, `CC0-1.0` for cases we made ourselves |
| `group` | string, optional | cases that are not independent: the two halves of a pair, one question in two orders, one chat template in several worlds. Intervals are computed over groups. Missing: the case is its own group |
| `source` | object, optional | `{"name", "ref", "revision"}`: where it came from. `name` + `ref` must not appear in both the development and the sealed set |
| `note` | object, optional | facts for the report only, for example `{"evidence_at": 12416}`. Never shown to an arm |

### 1.1 `inputs` of a judge case

| Field | Meaning |
|---|---|
| `rule_prompt` | the criteria, with `{{name}}` places |
| `output_type` | `"Pass/Fail"`, `"score"` or `"choices"` |
| `choices` | list of strings, for `choices` |
| `multi_choice` | bool, default false |
| `values` | object: one text per place in the prompt |
| `media` | object, optional: place name to an image or PDF file in the cache folder (`$AGENT_BENCH_CACHE`). The runner sends it as a data URL |
| `trace` | object, optional: `{"id", "name", "spans": [{"id", "name", "observation_type", "status", "input", "output"}]}`. The arm reads it with its trace tool |
| `agent_mode` | `"agent"`, `"auto"` or `"quick"`, default `"agent"` |

### 1.2 `inputs` of a chat case

Owned by `chat/`. The report reads nothing in it.

### 1.3 `truth`

| `type` | Other fields | Right when |
|---|---|---|
| `pass_fail` | `value`: `"Pass"` or `"Fail"` | same word, case ignored |
| `score` | `value`: 0 to 1, `tolerance`: number, `levels`: number of steps of the scale | distance to `value` is not more than `tolerance` |
| `choice` | `value`: list of strings | same set. Letter case and white space do not count: compared with the function by which the product accepts a choice |
| `solved` | whatever `chat/` needs to check it | the chat check says so (`correct` in the result) |

## 2. Result of one run

One line per attempt. Lines are only appended.

| Field | Type | Meaning |
|---|---|---|
| `run_id` | string | `<case_id>.<arm>.r<repeat>.a<attempt>` |
| `case_id`, `kind`, `stratum` | string | copied from the case |
| `case_sha` | string | hash of the whole case. A result of an older version of the case is refused |
| `arm` | `"A0"`, `"A1"`, `"A2"` | A0 `python`, A1 `python_v2`, A2 `omega` with the second look |
| `repeat` | int | 0 is the main run. 1, 2 ... are for the flip rate only |
| `attempt` | int | 1, 2, 3. A new attempt is made only after `transport`, `not_measured` or a takeover, never because of the answer |
| `status` | string | see below |
| `answer` | any or null | `"Pass"`, `0.75`, `["B"]`, or the chat's final text |
| `correct` | bool or null | null only for `transport` and `not_measured` |
| `error` | string or null | a code, never provider text |
| `seconds` | number | time of the run without the time the recorder held a request back |
| `held_seconds` | number | that time |
| `deadline` | bool | ended by the time limit: cut off, or told to finish because of it |
| `usage` | object | from the recorder: `calls`, `input_tokens`, `cached_tokens`, `cache_write_tokens`, `output_tokens`, `cost_usd` (cached tokens at their own price, as far as the route reports them), `retries`, `helper_calls`, `usage_missing` |
| `engine` | object or null | `name`, `profile`, `reason`, `version`, `takeover` (null or `{"code", "at_call"}`), `finish`, `repairs`, `second_look` (null or see 2.2) |
| `facts` | object | extra counts. Chat uses `invented_ids`, `unconfirmed_writes`, `wrong_writes` (numbers). Judge cases: see 2.1. The report adds up every number it finds |
| `build` | string | commit and a hash of the uncommitted changes. `rehearsal of ` stands before it when a script answered in the place of the model |
| `model` | string | the model of the run. Missing in older files: `claude-opus-5-6` |
| `finished_at` | string | UTC |

`status`:

| Value | Meaning | Counted |
|---|---|---|
| `ok` | the run ended with a usable answer | right or wrong |
| `no_answer` | the run ended without one, for any reason that lies with the arm | **wrong**, and as "no verdict" |
| `transport` | the last request of the run failed on its way: 408, 409, 425, 429, 5xx, cut connection | not at all. Reported apart |
| `not_measured` | a tool gave the arm only a part of the data, because our own machine was too slow (`query_complete` is false). Also when the answer is right | not at all. Reported apart, with the number of cases that never got a full run |

A crash of our own code is none of these. It writes no line, the run is made again, and the same crash a second time stops the benchmark.

For one case, arm and repeat the report uses the first attempt that is not `transport` or `not_measured` and has no takeover.

A file that the runner would not have written is refused as a whole, with file and line: a missing field or one of the wrong type, an unknown arm or status, a
`repeat` or `attempt` outside 0 to 99 and 1 to 99, a `run_id` that does not fit, the same run twice (also in two files), a result without its case or of an
older version of it, a `correct` that does not fit the answer, a line that is no JSON. Only the last line of a killed run may be cut. It is named and left out,
and the runner takes it away before it goes on. Messages never name a case, because the file can be a sealed one.

### 2.1 `facts` of a judge case

| Name | Meaning |
|---|---|
| `evidence_missed` | what the arm could have been shown of the case and was not: characters, letters and digits only, a file counts as one. Values, files and trace. For A0 only the first 4,000 characters of a field of a span, because its tool gives no more |
| `evidence_was_sent` | only for a case with a file, an image or a trace. 1 when all of it was in the requests: the whole file, the decisive line of a constructed trace, every word of any other trace |
| `shown_sha` | hash of all requests up to the verdict, without the IDs of the run, the trace and its spans. Two runs with the same hash have shown the model the same |

### 2.2 `second_look` of a judge on A2

The second look sends the same request as the answer before it and one note more, and the verdict comes back in the same form. It is known by the words of that
note, which the product owns (`judge_notes(...)["check"]`). `judge/look.py` reads it from the requests.

| Field | Meaning |
|---|---|
| `before`, `before_correct` | the first verdict, and whether it was right |
| `said`, `said_correct` | the verdict that the second look gave itself. null: it gave none |
| `asked_for_more` | it called tools instead: it wants to read on |
| `refuted` | the run went on after it. It does so only when the second look did not say the same again |
| `full_price_usd`, `cost_usd` | the price of the second look and of everything after it, in both ways of counting |

The verdict in the end is `answer` of the line. A line whose second look lacks one of these fields is refused.

## 3. `recorder.py`

A small OpenAI-shaped relay on 127.0.0.1. Every arm sends every model request through it. It adds the key itself: the arm gets a dummy.

The model comes from `AGENT_BENCH_MODEL`, as the route knows it: `claude-opus-5-6` (the default), `gpt-6.3-astra`, `vertex_ai/gemini-3.7-flash`,
`vertex_ai/gemini-3.5-flash-lite` or `vertex_ai/gemini-3.1-flash-lite`. `PRICES` has the price of each. A results file holds one model. The readers of chat answers are
always Claude Opus 5.6, and take their address from the same `AGENT_BENCH_UPSTREAM`. Gemini goes through a gateway without `model_fallbacks`.

```python
ROUTE_MODEL = os.environ.get("AGENT_BENCH_MODEL") or "claude-opus-5-6"
MODEL = ROUTE_MODEL.rpartition("/")[2]


class BenchmarkHalted(RuntimeError):
    reason: str  # "wrong_model" | "upstream_503" | "upstream_400" | "upstream_401"
    # | "upstream_402" | "upstream_403" | "upstream_404" | "call_limit" | "no_model_calls" | "crash <what> at <file>:<line>"
    # | "dollar_limit" | "price_unknown" | "bad_ledger", see purse.py


class Recorder:
    def __init__(
        self,
        *,
        upstream: str
        | None = None,  # default: $AGENT_BENCH_UPSTREAM, else $ANTHROPIC_BASE_URL
        key_env: str = "ANTHROPIC_AUTH_TOKEN",  # name of the variable, never the key
        log_path: Path
        | None = None,  # requests and replies, JSONL. None: keep them in memory only
        max_in_flight: int = 2,
        per_minute: int = 40,
        max_calls: int | None = None,  # hard stop for the whole recorder
        name_runs: bool = False,  # only for a scripted model, see scripted.py
    ): ...
    def __enter__(self) -> "Recorder": ...
    def __exit__(self, *exc) -> None: ...
    def open_run(self, run_id: str) -> "Tape": ...
    def raise_if_halted(self) -> None: ...  # call it after every run

    halted: str | None


class Tape:
    run_id: str
    calls: list[Call]

    def client_kwargs(self) -> dict: ...  # for FalconLLMClient(**tape.client_kwargs())
    def close(self) -> None: ...  # later requests of this run are refused
    def settle(
        self, seconds=10.0
    ) -> None: ...  # call it before you read `calls` or `usage()`
    def usage(self) -> dict: ...  # the `usage` object of section 2
    @property
    def held_seconds(self) -> float: ...
    @property
    def ended_in_transport_error(self) -> bool: ...


@dataclass
class Call:
    number: int
    request: dict  # body as the arm sent it, without headers
    asked_model: str  # what the arm asked for; the relay always sends ROUTE_MODEL
    status: int  # 0: no answer from upstream
    model: str | None  # what upstream says it was
    text: str
    tool_calls: list[dict]  # {"name", "arguments"}
    finish_reason: str | None
    usage: dict
    seconds: float
    held_seconds: float
    error: str | None  # a code
```

Rules it keeps:

- A 200 reply that names another model, or none, halts the recorder with `wrong_model`. The arm never sees that reply, and every later request is refused.
- A reply may name the model as it is, as `google/<model>`, or with the date of its snapshot.
- 402 halts it with `upstream_402`. Four runs in a row that end with a 400 halt it with `upstream_400`, and none of them is booked. Fewer count as wrong answers.
- 503 halts it with `upstream_503`: house rule. With a model that is not Claude only the second one in a row does. Start the same command again later; finished runs are skipped.
- Keys and headers are never stored, logged or printed.
- Any model the arm asks for (Falcon's summary helper asks for a small one) is replaced by `MODEL` and counted in `helper_calls`.

## 4. `runner.py`: the same order, retries and resume for both kinds

```python
@dataclass
class Outcome:
    answer: Any  # None: no usable answer
    correct: bool
    error: str | None = None
    deadline: bool = False
    engine: dict | None = None
    facts: dict = field(default_factory=dict)


def run_matrix(
    cases: list[dict],
    arms: Sequence[str],
    run_case: Callable[
        [dict, str, Tape], Outcome
    ],  # an exception is a crash of ours, not an answer
    *,
    recorder: Recorder,
    results_path: Path,
    repeats: int = 1,
    workers: int = 2,
    max_attempts: int = 3,
    build: str | None = None,  # default: arms.build_name()
) -> None: ...
```

`run_case` runs one case on one arm and checks the answer. `run_matrix` opens the tape, decides `transport` from the tape, writes the line, repeats after `transport` or a takeover, changes the order of the arms from case to case, and skips what the results file already holds. It raises `BenchmarkHalted`.

`arms.configure(arms)` sets the switches for this process; call it once after `django.setup()`.
`arms.warm_up(arms)` starts the engine of A2 before the first run; without it a slow start is counted as a takeover.
`arm_choice(arm, surface="eval") -> EngineChoice` gives the engine of an arm, or raises. It never hands out another engine than the arm names.

`scripted.ScriptedModel` stands where the model would, for tests and rehearsals without a model: `Recorder(upstream=model.address, name_runs=True)`.

### 4.1 Before a judge run that costs money

1. `python -m ee.agent_bench.judge.run --rehearse --results <file> --arms A0 A1 A2`: every case on every arm, with a script in the place of the model.
2. `python -m ee.agent_bench.judge.run --probe --results <other file>`: at most $0.50 on the paid route. One case with a PDF, one with an image and one of plain text, as A1 sends them: does the
   route take them, `temperature` 0.2 included, does the file arrive, and does it report cached tokens? After a refusal it tries which part was refused.
3. `python -m ee.agent_bench.judge.run --rehearsal <file> --results <other file> --arms A0 A1 A2 --dollars <limit>`

Without `--cases` all of them take the development set of record, `sets/judge-development-3.jsonl` in the cache folder, SHA-256 `87ff219feee7...`, and check its
hash (`judge/cache.py`). A set that it has replaced is refused.

The third command first checks the results of the first one (`judge/evidence.py`) and does not start when

- the checkout differs from its commit, or the rehearsal was made on another commit or with other benchmark code,
- a case of the set has no finished run in an arm, or has changed since,
- an arm was not sent evidence that it can reach. What A0 cannot reach is printed as a fact,
- an arm is sent the same for two cases with different right answers,
- A2 took no second look at a case, though nobody had told it to finish.

`--first` and `--stratum` make the run smaller, never the check.

`--dollars` is needed and has no default. It is one limit over all arms, repeats and restarts with these results. When it is reached the command ends with 2, finished
runs are kept, and the same command with a higher limit goes on.

### 4.2 `purse.py`: the limit in dollars

`CappedRecorder(dollars=..., ledger=...)` is the recorder of everything that costs money, for judge and chat. The ledger lies beside the results,
`<results>.spent.jsonl`; that of the probe is `<results>.probe.spent.jsonl`.

- A request goes out only if the sum holds even when it costs the most that it can: every byte of text as a token, 4,784 tokens for an image or a page of a PDF, all at
  the price of writing to the cache, and a reply as long as its limit. It is booked at that price, on the disk, before it goes out, and set right when it is back.
  So a killed process forgets nothing.
- While others are under way a request waits for what they give back. It stops with `dollar_limit` when none is and it still does not fit.
- Any number of threads and processes can share a ledger.
- `price_unknown` stops everything: a request without a limit for its reply or with a PDF whose pages cannot be counted is not sent, and a reply that does not say
  what it has used, or says zero, belongs to no result.
- `bad_ledger`: a line without a price, or a ledger that has become shorter. Results whose ledger is gone are not continued.

## 5. `report.py`

```python
def load_cases(path) -> list[dict]          # checks every field of section 1
def load_results(*paths, cases=None) -> list[dict]   # raises BadResults, see section 2
def build_report(cases, results, *, sealed: bool = False) -> dict
def render(report: dict) -> str             # Markdown
```

`python -m ee.agent_bench.report --results <file> [--cases <file>] [--out <folder>]`. Without `--cases` it takes the development set of the judges.

- It reads judge and chat cases, together or apart, and decides them apart.
- `sealed` is switched on by itself for a file under `$AGENT_BENCH_SEALED_DIR`: totals per stratum only, no case ID, no group, no text. It cannot be switched off for such a file.
- Beside the total it shows the cases with evidence to find (`agent_trajectory`, `deep_evidence`, `grounding`), the same without the ones we made, and all cases without the ones we made. They decide nothing.
- For A2 on a development set of at least 200 cases it gives the gate to the sealed set: `go` (3 points or more), `stop` (below 1 point) or `more` (200 more cases of the same strata; over all 400 there is only `go` or `stop`).
- Cost stands there twice. The limits read the first one: list price, every token of the input at the full price. Beside it: the same with the tokens that came from
  the cache at their own price, as the route reports them. A1 and A2 begin with the same requests, so on a route with a cache the one that runs later can read what
  the other has written; the second number is therefore no fair comparison of the two. On the hosted gateway a user pays the second one.
- For A2 a table of its own shows whether the second look is worth its price: how many wrong verdicts it made right and how many right ones wrong, by stratum, with
  the exact p, its share of the cost, and the cost of each verdict won. It compares the verdict before and after in the same run.
- A gain counts only when both hold: exact McNemar p below 0.05, and the 95% interval over groups above zero.
- For chat cases the checks of `chat/decision.py` must hold as well. Less than 10 points, a tie included, is reported as `not_shown`, 5 to 10 points with
  every other limit kept as `below_limit`, and nothing is decided while an answer is unread (`result_of`).
- Results of a rehearsal are shown with a warning, never win and open no gate.
- Lower-level parts, if you need one: `stats.wilson(hits, n)`, `stats.mcnemar_exact(only_old, only_new)`, `stats.group_interval(...)`, `rule.decide(...)`.
