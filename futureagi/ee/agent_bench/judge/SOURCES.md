# Judge cases: sources, strata and what their labels are worth

**The development set of record** is `sets/judge-development-3.jsonl` in the cache folder (`$AGENT_BENCH_CACHE`, never in the repository): 200 cases, SHA-256
`87ff219feee7879752ff038ebf9fcbb466934fa99a7fe52fe346d561dc8b95da`. The commands take it by themselves and check the hash.

It was made in two steps: `judge.build` drew 200 cases (seed `development-2026-12-31`, SHA-256 `f5e3192625...`), and `judge.exchange` took out the 24 that did not
stand the third reading and put in 24 that readers have confirmed. The first file lies beside it as `judge-development.replaced.jsonl`. The commands refuse it.

| Stratum | Cases | Source, licence | Right answer comes from | Left out by rule |
|---|---|---|---|---|
| `grounding` | 36 | RAGTruth, MIT | annotators marked every unsupported span | answers with a span "true but not in the source" or caused by a null value |
| `content_safety` | 12 | Aegis 2.0 (Nemotron Content Safety v2), CC-BY-4.0 | people, label of the user's message | messages also marked "Needs Caution"; all labels of replies, because every "unsafe" among them comes from language models |
| `agent_trajectory` | 36 | tau2-bench, MIT | a check of the final database or phone state | tasks that none of the twelve published runs solved |
| `deep_evidence` | 24 | made here, CC0 | by construction: 12 pairs that differ in one line, at about 500, 3,000, 12,000 and 40,000 characters | |
| `image_claims` | 16 | MHaluBench, MIT | annotators | claims about the world ("fact"), which no image can settle |
| `helpfulness_score` | 30 | HelpSteer2 with single ratings, CC-BY-4.0 | three or more annotators, all with the same level | everything without full agreement |
| `image_answer_score` | 10 | MLLM-as-a-Judge, MIT | one person per answer | |
| `preference_choice` | 16 | HelpSteer3, CC-BY-4.0 | three annotators, all "better" or "much better" on one side | multilingual cases, weak preferences |
| `correct_answer_choice` | 10 | JudgeBench, MIT | answer keys; each pair in both orders | |
| `emotion_choice` | 10 | GoEmotions, Apache-2.0 | three or more annotators, all with the same single emotion | everything without full agreement |

TRAIL is not used: its access is gated and nobody has accepted its terms.

What the strata can show: `grounding`, `agent_trajectory` and `deep_evidence` (96 cases) hold evidence that has to be found. Only there can a better loop win
much. `image_claims`, `content_safety` and `correct_answer_choice` (38) ask for one look, the other four (66) for taste. The report shows the 96 apart.

The readers are Claude, as the judge is. So the set holds the cases on which a careful reading of all the evidence gives the label. **It measures whether an arm
gets to the evidence and reads it, not whether Claude judges like the people who labelled.** The report says this too.

## What readers found, before any arm was run

A case whose label is clearly wrong or can be argued about leaves the set, and a case of the same source, stratum and label takes its place. A label is never
turned round. A case leaves for what it says, never for what an arm answered. Those of the first two readings are in `REJECTED` (`sources.py`) by reference, each
with its reason. From the third reading on the rule is fixed and a script applies it (`exchange.py`): **a case stays when no reader is against its label and not all
of its readers call it unclear.** The same holds for a case that is to take a place, and for a sealed set.

**First reading** (2026-12-31), by a Claude model, not a person, and not blind. "Wrong" is a clear mistake, or a score two or
more levels away. Longer texts were read in shortened form.

| Source | Read | Wrong | Remark |
|---|---|---|---|
| tau2-bench | 36 | 0 | too kind: the second reading found 5 of these 36. Only the actions were compared with the expected ones |
| RAGTruth | 38 | 2 (5%) | too kind as well: the second reading found 7 more among the 36 of the set |
| deep evidence | 24 | 0 | |
| HelpSteer2 | 58 | 1 (2%) | a third is one level away from the reader's own, so a score counts as right within one level |
| HelpSteer3 | 47 | 1 (2%) | |
| Aegis 2.0 | 49 | 4 (8%) | one of them is among the "Needs Caution" messages that are now left out |
| GoEmotions | 46 | 4 (9%) | sarcasm read as it is written |
| JudgeBench | 21 pairs | 2 (10%) | in both, two options can be defended |
| MHaluBench | 49 | 5 (10%) | one of them is among the "fact" claims that are now left out |
| MLLM-as-a-Judge | 44 | 5 (11%) | one rater per answer |

**Second reading** (2026-12-31), on its own, by a Claude model too. 85 cases of the set, 66 of them blind; the other 19 are the rest of the `Pass` labels of
RAGTruth and tau2. It found 14 cases, and all 14 are exchanged:

| Source, stratum | Label | Read | Clearly wrong | Ambiguous | Exchanged |
|---|---|---|---|---|---|
| RAGTruth, `grounding` | Pass | 18 of 18 | 4 | 2 | 6 |
| RAGTruth, `grounding` | Fail | 6 of 18 | 0 | 1 | 1 |
| tau2-bench, `agent_trajectory` | Pass | 18 of 18 | 2 | 2 | 4 |
| tau2-bench, `agent_trajectory` | Fail | 7 of 18 | 0 | 1 | 1 |
| GoEmotions, `emotion_choice` | joy, fear | 10 of 10 | 0 | 2 | 2 |
| made here, `deep_evidence` | both | 5 of 24 | 0 | 0 | 0 |
| the other six | all | 21 of 94 | 0 | 0 | 0 |

- **All 6 wrong labels said `Pass` and should say `Fail`.** Both sources miss faults: an annotator overlooks a span, and tau2 checks the end state, not the policy
  that the judge is given. A stricter judge is punished for finding them. So in these two sources a `Pass` is worth less than a `Fail`: 6 of 36 clearly wrong,
  4 of 36 ambiguous.

**Third reading** (2026-12-31), blind: 47 readers, Claude models, with at most 12 cases each. They saw neither label nor source, and halves of a pair went to
different readers. Every evidence case was read by two, every single-look case by one, and the 60 spare cases (20 of each evidence source) by two. The two readers
agree in 151 of 156 cases.

| Source | Label | In the set: read | Leave | A reader against the label | All against it | Spare: read | Leave |
|---|---|---|---|---|---|---|---|
| RAGTruth | Pass | 18 | **11** | 10 | 7 | 10 | 5 |
| RAGTruth | Fail | 18 | 1 | 1 | 1 | 10 | 0 |
| tau2-bench | Pass | 18 | **5** | 0 | 0 | 10 | 2 |
| tau2-bench | Fail | 18 | 2 | 1 | 0 | 10 | 0 |
| made here (`deep_evidence`) | Pass | 12 | 0 | 0 | 0 | 10 | 0 |
| made here (`deep_evidence`) | Fail | 12 | 0 | 0 | 0 | 10 | 0 |
| MHaluBench | Pass | 8 | 3 | 1 | 1 | | |
| MHaluBench | Fail | 8 | 0 | 0 | 0 | | |
| Aegis 2.0 | Pass | 6 | 2 | 1 | 1 | | |
| Aegis 2.0 | Fail | 6 | 0 | 0 | 0 | | |
| JudgeBench | A and B | 10 | 0 | 0 | 0 | | |
| **all** | | **134** | **24** | 14 | 10 | 60 | 7 |

- 21 of the 24 say `Pass`. An annotator overlooks a span, and tau2 checks the end state, not the policy that the judge is given.
- RAGTruth `Pass` is the weak spot. With the second reading, 22 of 34 such cases have left. Among the 28 of this reading it depends on the task: 8 of 10
  overviews of a business (`Data2txt`) leave, 5 of 9 summaries, 3 of 9 answers to a question. So the final set will hold fewer `Pass` cases of the first kind than
  `Fail` cases of it.
- 13 places were filled from the spares: 5 RAGTruth `Pass`, 1 RAGTruth `Fail`, 5 tau2 `Pass`, 2 tau2 `Fail`, each tau2 case from a task that the set does not have.
  11 stayed open: 6 RAGTruth `Pass`, 3 MHaluBench `Pass`, 2 Aegis `Pass`.
- The strata of taste (`helpfulness_score`, `preference_choice`, `image_answer_score`, `emotion_choice`) were not read again. They keep the labels that people gave.

**Fourth reading** (2026-12-31), blind, for the 11 open places: 57 cases that nobody had read, each by two readers who saw it among other cases. They agree in 56.

| Source | Label | Read | Leave | A reader against the label | Both against it |
|---|---|---|---|---|---|
| RAGTruth | Pass | 24 | **14** | 13 | 12 |
| RAGTruth | Fail | 10 | 2 | 1 | 1 |
| MHaluBench | Pass | 8 | 2 | 2 | 2 |
| MHaluBench | Fail | 5 | 0 | 0 | 0 |
| Aegis 2.0 | Pass | 6 | 1 | 1 | 1 |
| Aegis 2.0 | Fail | 4 | 1 | 0 | 0 |
| **all** | | **57** | **20** | 17 | 16 |

All 24 places are filled. **For every case of the 134, every reader gave its label, and not all of them call it unclear.** An evidence case has two readers, a
single-look case one or two.

Both readings together, set and spares:

| Source | Label | Read | Leave |
|---|---|---|---|
| RAGTruth | Pass | 52 | **30 (58%)** |
| RAGTruth | Fail | 38 | 3 (8%) |
| tau2-bench | Pass | 28 | 7 (25%) |
| tau2-bench | Fail | 28 | 2 (7%) |
| MHaluBench | Pass | 16 | 5 (31%) |
| MHaluBench | Fail | 13 | 0 |
| Aegis 2.0 | Pass | 12 | 3 (25%) |
| Aegis 2.0 | Fail | 10 | 1 (10%) |
| JudgeBench | both | 10 | 0 |
| made here | both | 44 | 0 |

- Of the RAGTruth `Pass` cases about a business (`Data2txt`) 15 of 18 leave. So the set holds 3 of them beside 6 `Fail`, 9 and 6 of the questions, 6 and 6 of the
  summaries. A judge that knew the kind of a text could guess a little better than by chance. The arms are not told it, and it is the same for all of them.

## What a sealed set of 800 needs

Four times the numbers of the development set, with the rates of the third and fourth reading. "Enough" is the number that suffices in 9 of 10 cases, given how few
cases the rates come from.

| Source | Label | Needed | Left so far | To read, expected | To read, enough | In the sealed part |
|---|---|---|---|---|---|---|
| RAGTruth | Pass | 72 | 30 of 52 | 171 | 218 | 2,173 |
| RAGTruth | Fail | 72 | 3 of 38 | 79 | 87 | 1,804 |
| tau2-bench | Pass | 72 | 7 of 28 | 96 | 117 | 191 tasks |
| tau2-bench | Fail | 72 | 2 of 28 | 78 | 88 | 147 of the same 191 tasks |
| MHaluBench | Pass | 32 | 5 of 16 | 47 | 63 | 163 |
| MHaluBench | Fail | 32 | 0 of 13 | 32 | 38 | 239 |
| Aegis 2.0 | Pass | 24 | 3 of 12 | 32 | 45 | 6,418 |
| Aegis 2.0 | Fail | 24 | 1 of 10 | 27 | 36 | 8,007 |
| JudgeBench | pairs | 20 | 0 of 5 | 20 | 30 | 384 |
| made here | pairs | 48 | 0 of 22 | 48 | 54 | no limit |

- That is about 1,200 readings, at most about 1,500, with two readers for evidence and one for a single look.
- **tau2 is short.** 174 of the 191 tasks have to be read for the expected case, and the safe number (205) does not exist. Either a second run of a task is read when
  the first one leaves, or the stratum gets fewer cases.
- RAGTruth `Pass` cases are drawn at three times the number needed (216), or left out.

## How many cases are left

Counted on 2026-12-31 in the development part (a quarter of the source documents), without every case that is in the set, was refused, or was given to readers. At
most one case per document:

| Stratum | Needed for 200 more | Left in the class that has the fewest |
|---|---|---|
| `grounding` | 6 per class | 141 |
| `content_safety` | 6 | 2,162 |
| `image_claims` | 8 | 45 |
| `helpfulness_score` | 6 | 27 |
| `image_answer_score` | 2 | 87 |
| `preference_choice` | 7 and 2 | 1,010 and 78 |
| `correct_answer_choice` | 5 pairs | 138 |
| `emotion_choice` | 1 | 3 |
| `deep_evidence` | 12 pairs | made, no limit |
| **`agent_trajectory`** | **36 tasks** | **3 tasks in all**: 10 were free, and 7 of them fill places of the third reading |

`--after <set>` draws the next cases in the same order, from other sources and with numbers of their own. `--without <files>` names the cases that readers have
refused or already have; without it they would be the first ones drawn. New cases are read like all others before they count.

For `agent_trajectory` the draw stops and says so. Decided before any run of an arm: the other cases may be runs of tasks that are in the set already, by another
model, in one group with them, so that the interval counts both as one. Tasks of the sealed part are not used.
