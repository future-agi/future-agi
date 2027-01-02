# The loop of Falcon and of agent evals

Falcon, the chat in the app, and the judge of agent evals work in a loop: ask the
model, run the tools it asks for, ask again, and end with an answer. A setting chooses
which loop an organization gets. This page is for the people who run an installation.

| Value | What runs |
| --- | --- |
| `python` | The loop as it always was. This is the default. |
| `python_v2` | The same Python loop on a repaired host. The host decides what the model reads, when a run must end, and which changes need a yes. |
| `omega` | The same repaired host. [Omega](https://github.com/future-agi/omega) chooses the next step, in a Node process beside the Python one. |

`python_v2` and `omega` are called **v2** here.

**Exchanging the loop alone does not change accuracy.** `omega` and `python_v2` make
the same requests in the same order; a test compares them on 1,000 random runs. What
differs between `python` and v2 is the host, and we make no claim here about how much
that changes answers or scores. Expect the scores of v2 to differ from the old ones,
and measure on your own data before you rely on them.

Omega only learns counts and flags, for example "reply 4 has 3 tool calls". It gets no
prompt, no answer, no tool name and no key. When it is lost in the middle of a run,
Python goes on from the same point: nothing is run or billed twice, and the record of
the run says so.

## The switch

| Setting | Meaning |
| --- | --- |
| `AGENT_ENGINE_CHAT` | the loop of Falcon chat, for everyone |
| `AGENT_ENGINE_EVAL` | the loop of agent evals, for everyone |
| `AGENT_ENGINE_ORGS` | single organizations: `<org uuid>=python_v2,<org uuid>:eval=omega`. An entry with `:chat` or `:eval` wins over one without, and both win over the two settings above. |
| `AGENT_ENGINE_SECOND_LOOK` | judges on `omega` try once to prove their verdict wrong. Off by default. |
| `OMEGA_ENGINE_NODE`, `OMEGA_ENGINE_BUNDLE` | where Node 26 and the engine file are, when they are not in the backend image. Where one of the two is missing, `omega` runs as `python_v2`, and the record says `engine_not_installed`. |
| `OMEGA_ENGINE_MEMORY` | see [Memories](#memories) |

The [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
has the Helm names. The API and every worker need the same values. A change needs a
rolling restart; there is no switch in the app.

A typing error behind an organization ID puts that organization on `python`. An entry
without a valid ID is ignored. Both are logged.

Quick evals make one model call. On v2 they use the repaired host, always with the
Python loop: on `omega` their record says `python_v2` and `quick_run`. Runs without an organization, Protect, code evals and LLM evals do not
follow the switch.

## Before you switch an organization

1. **Migrate before the new code starts.** Helm and Compose do this. If you start
   containers yourself, run `migrate` first: the new code needs two new tables and a new
   field of the chat messages.
2. **Decide whether to freeze the corrections its judges learn from.** They go on
   working as before until you publish a set. See [Calibration sets](#calibration-sets).
3. **Do not switch it while one of its simulations runs.** The calls of one run would
   be graded in two ways.
4. **Start no new evals during the rolling restart.** An old and a new worker could
   begin the same group with different grading.
5. **Tell its people** that scores of new tasks can differ from those of old ones.
   Evals can also cost more or less than before, and a weekly spend limit stops a task
   that reaches it. Look at the cost of a small task first.

Start with one organization, and chat and evals apart.

## Groups: one task is graded in one way

An eval task and an evaluation column of a dataset are many runs on many workers, some
of them over months. If each run followed the setting, one set of scores would mix two
kinds of grading. So each of them keeps its grading:

- A task or column that has no finished result when its first v2 run starts takes v2.
- One that has finished results goes on with the grading they have, normally the old
  one.
- Evals from the playground, the API and the SDK have no group. They follow the setting.

Rows that are added from another dataset bring their results as they are. Such a column
can hold both kinds of grading. The record of each result says which one it is.

### Move a task or a column

When the scores of a running task may change, move it on purpose:

```sh
python manage.py move_agent_evals --kind eval_task --id <task id> --by <your email>
python manage.py move_agent_evals --kind eval_column --id <evaluation id>
```

It takes the grading of the organization's current setting, or the one you name with
`--profile legacy|v2|v2+look`. It stores when and by whom it was moved. Results that
are there already stay as they are; run the rows again if you want one kind only.

Run it where the settings of the workers are, in the backend container:

```sh
SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false \
  python manage.py move_agent_evals --kind eval_task --id <task id>
```

## Calibration sets

When people correct the verdicts of an agent judge, the judge gets the most similar
corrections as examples, and a new correction works at once. So a score can change
without any change of the eval. This is the same on all three loops.

On v2 you can freeze them: publish a calibration set for a template. **From then on a
v2 judge only sees the corrections of the newest published set.** A new correction has
no effect until you publish the next one, so tell the people who correct verdicts: the
app promises them that it works. Templates without a published set go on with the live
corrections. The old loop does not read sets.

```sh
python manage.py build_calibration_set --template <id> --organization <id>            # a draft
python manage.py build_calibration_set --template <id> --organization <id> --publish
```

It says how many corrections are in it, and how many have no vector and cannot be found.
A set holds the IDs of the corrections and no text. A published set never changes: build
the next version to add new corrections. A correction that is deleted or edited drops
out of all later runs at once. Run the command in the backend container, as above.

## What is recorded

Every v2 run records names, counts and codes:

- **Chat:** with the message (`run_info`): engine and its version, why this engine, why
  the run ended early, model calls, tokens, cost, time, and which memories were read.
- **Evals:** with the result, or with the error of a run without a verdict: engine,
  `profile` (`v2` or `v2+look`), model calls, `calibration`: the corrections that were
  shown and the published set they come from (`set` is empty for live corrections), and
  `evidence_gaps`: what the judge had to do without, for example `empty_inputs`,
  `evidence_trimmed` or `turn_limit`. `finish` says why the host asked for the verdict
  while the judge still read, for example `nothing_new`: it only repeated its reads.
- **Log:** one event `agent_run_finished` for each run, also after a failure or a Stop.
- **Metrics:** `agent_runtime.runs`, `agent_runtime.takeovers`, `agent_runtime.breaches`,
  and starts, ends and memory of the engine processes.

These records hold no text, with one exception: when a chat reply was stopped or failed,
`run_info` keeps how it ended and the sentence the user was shown. Replies on `python`
keep that too, and nothing else that is new.

A chat on v2 also keeps, with each reply, up to 24,000 characters of what its tools
returned, so that the next message can build on it. This text is saved in Postgres beside
the answer. The API and the app never show it. Deleting a chat only hides it: its messages
and this text stay in the database.

A chat on v2 also writes down each change before it makes it. If the worker is killed or
the database is gone for a moment, the next message in that chat starts from what was
begun and what came of it, and a change that may have been made is not repeated without
a yes.

## When to stop

Look at one day with at least 200 runs. Go back when:

- the engine was lost in more than 1% of the runs (`agent_runtime.takeovers`), or there
  is any `agent_runtime.breaches`. That is a run in which the engine asked for a step
  that was not its turn; Python finished it.
- runs without a verdict are more than 1 percentage point above the same organization's
  week before.
- the 95th percentile of the time for one eval is more than 1.5 times that of before.
- the median cost of an eval is more than 1.5 times, or the 95th percentile more than
  2.5 times that of before.

## Going back

Set the value back to `python` and restart. Nothing has to be moved: the old loop ignores
what v2 has stored. After that every run is on the old loop, also those of a group that
has v2 results.

- **Going back in the middle of an eval task mixes the gradings.** Its old results are
  v2, the new ones are not. The record of each result says which one it is. Let running
  tasks end first, or run their rows again afterwards.
- **An image from before this change refuses to migrate** a database that is newer than
  itself, and Helm and Compose wait for that job. Start it with
  `FI_ALLOW_UNKNOWN_MIGRATIONS=true` ([INSTALLATION.md](../INSTALLATION.md) says where).
  It leaves the new tables and the new field alone.
- **After going back to an old image, an organization with v2 eval rows cannot be erased
  for good, nor an eval template with a calibration set,** until the two new tables are
  dropped: the old code does not know them, and the database refuses to delete what they
  point to. Either erase them with the new image, or drop `model_hub_agentenginegroup`
  and `model_hub_evalcalibrationset` first. That loses which grading each group has, and
  the published sets. The same holds for old workers during a rolling restart. Deleting a
  template in the app is no erasing: it only hides the template, and it works.

## Memories

Falcon's memories stay where they are, in Postgres, one list for each workspace. When a
workspace has more than fit into a prompt, `python` reads the newest 20. A v2 chat reads
the ones that share words with the message, and always keeps places for the newest ones
and for those a person asked to save. A memory that looks like a password or a key is not
saved.

`OMEGA_ENGINE_MEMORY=true` lets Omega rank them instead, for organizations on `omega`.
**It is off, and it finds less than the word search**: in our check it found fewer of the
memories that a question needed, and took longer.

Judges have no memory: an eval reads none, stores none and has no tool for it.

## What stays out

- The switch does not change the public API or the SDK. What counts as a yes is the same on
  all three loops, and so are the questions about who has access. A v2 chat asks about more,
  because it reaches more tools: before every deletion, before every change with a tool that
  the page does not offer and its search has found, and, once the chat has read data of the
  workspace, before such a tool sends text out of the platform, as a web search does. Who
  asks for the web search in the message gets no question about it.
- The error localizer, cluster analysis, Insights and the background analyses keep their
  own loops.
- Omega does not store memories, does not see prompts, and does not call a model or a
  tool by itself.
- There is no switch that works without a restart. An engine that breaks is replaced by
  Python within seconds, for the runs that are under way too.
