"""Fit an agent evaluation's first user message before it is sent.

The client's Layer 1 cuts the middle out of a string message over the cap.
The first message carries the evaluated input together with optional
examples (feedback few-shots and ground-truth references), and the examples
used to push the input into that cut. This module decides, once, what the
first message holds: examples give way first, and an input that is over the
cap on its own is refused rather than graded on cut text.

Pure: no I/O and no evaluator state, so a caller outside the evaluator (an
ask's pre-launch check) can reach the same verdict with the same function.
"""

from dataclasses import dataclass, field

from ee.evals.llm.agent_evaluator.context.client import content_would_be_cut
from ee.falcon_ai.user_content import join_user_content

# The ground-truth builder starts every example with this header block.
GROUND_TRUTH_EXAMPLE_HEADER = "## Reference example "

# The feedback producer ends every example with one label line that starts
# with one of these (agentic_eval's EmbeddingManager.process_examples).
FEEDBACK_LABEL_PREFIXES = ("Feedback: ", "Corrected Label: ")


@dataclass(frozen=True)
class FirstMessage:
    """What the first user message holds after fitting."""

    # The user message text: the prompt, the few-shot text if kept, the row data.
    prompt: str
    # The ground-truth blocks that go in front of the prompt.
    ground_truth_blocks: list = field(default_factory=list)
    # How many examples of each kind gave way, and how many reference
    # examples are still sent (0 when every one gave way).
    feedback_dropped: int = 0
    ground_truth_dropped: int = 0
    ground_truth_kept: int = 0
    # The input alone is over the cap; nothing should be sent.
    refused: bool = False

    @property
    def examples_dropped(self) -> dict | None:
        if not (self.feedback_dropped or self.ground_truth_dropped):
            return None
        return {
            "feedback": self.feedback_dropped,
            "ground_truth": self.ground_truth_dropped,
            "ground_truth_kept": self.ground_truth_kept,
        }


def count_feedback_examples(texts) -> int:
    """How many feedback examples these few-shot text blocks hold."""
    return sum(
        1
        for text in texts or []
        if isinstance(text, str) and text.startswith(FEEDBACK_LABEL_PREFIXES)
    )


def split_ground_truth_examples(blocks) -> list[list]:
    """Group the builder's flat block list into one list per example.

    Blocks before the first header (none, as the builder makes them) stay
    with the first example, so nothing is lost or reordered.
    """
    examples: list[list] = []
    for block in blocks or []:
        text = block.get("text") if isinstance(block, dict) else None
        starts = isinstance(text, str) and text.startswith(GROUND_TRUTH_EXAMPLE_HEADER)
        if starts or not examples:
            examples.append([])
        examples[-1].append(block)
    return examples


def fit_first_message(
    *,
    prompt: str,
    few_shot_text: str = "",
    few_shot_count: int = 0,
    row_data: str = "",
    ground_truth_blocks=None,
    media_blocks=None,
) -> FirstMessage:
    """Decide what the first user message holds.

    The message is joined as the agent joins it: ground truth in front, then
    the prompt, the few-shot text and the row data, then media. Only a message
    the client would cut is changed: a list (media) message is sent as it is.
    Feedback few-shots give way first, as one piece; then ground-truth
    examples, the last retrieved (the least similar) first. If the prompt and
    the row data alone would still be cut, the grading is refused.

    ``few_shot_count`` is how many feedback examples ``few_shot_text`` holds;
    text given without a count is recorded as one.
    """
    examples = split_ground_truth_examples(ground_truth_blocks)

    def content(shots: str, kept: list[list]):
        text = prompt + shots + row_data
        gt = [block for example in kept for block in example]
        return text, gt, join_user_content(text, gt, media_blocks)

    text, gt, joined = content(few_shot_text, examples)
    if not content_would_be_cut(joined):
        return FirstMessage(prompt=text, ground_truth_blocks=gt)

    feedback_dropped = max(few_shot_count, 1) if few_shot_text else 0
    kept = list(examples)
    while True:
        text, gt, joined = content("", kept)
        if not content_would_be_cut(joined):
            return FirstMessage(
                prompt=text,
                ground_truth_blocks=gt,
                feedback_dropped=feedback_dropped,
                ground_truth_dropped=len(examples) - len(kept),
                ground_truth_kept=len(kept),
            )
        if not kept:
            return FirstMessage(
                prompt=text,
                feedback_dropped=feedback_dropped,
                ground_truth_dropped=len(examples),
                refused=True,
            )
        kept.pop()
