"""The examples a v2 agent judge gets: today's feedback search over a frozen pool.

With the live search a new correction changes scores without a new version of the
eval. Once an ``EvalCalibrationSet`` is published for a template, a v2 judge searches
that one: the same nearest corrections for the input, in the same scope, but only
those the set names, in the revision it names. Whatever was deleted or edited since
is left out and counted, and a search that could not run says so. Without a published
set it gets what the live search finds, as on the old loop.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from itertools import islice
from typing import Any

import structlog

from agentic_eval.core.database.ch_vector import (
    ClickHouseVectorDB,
    sanitize_sql_value,
)
from agentic_eval.core.embeddings import embedding_manager
from agentic_eval.core.embeddings.embedding_manager import (
    FEEDBACK_TABLE_NAME,
    EmbeddingManager,
)
from agentic_eval.core.embeddings.feedback_image_guard import (
    process_feedback_examples_safely,
)
from model_hub.models.agent_engine import EvalCalibrationSet
from model_hub.models.evals_metric import Feedback
from model_hub.services import agent_engine_groups
from model_hub.utils.eval_input_validation import is_empty_value
from model_hub.utils.optimization_feedback import (
    ID_BATCH_SIZE,
    DatasetFeedbackVectorDB,
)

logger = structlog.get_logger(__name__)

UNAVAILABLE = "calibration_unavailable"
# As in EmbeddingManager.retrieve_avg_rag_based_examples: the nearest rows read
# for each input, and the examples taken from those that all inputs share.
_ROWS_PER_INPUT = 20
_EXAMPLES = 5
# As process_examples writes them: an image stands between two tags, and audio is
# searched but not shown.
_BLOCKS = {"text": 1, "image": 3}


def _meta(key: str) -> str:
    return f"metadata.value[indexOf(metadata.key, '{key}')]"


# What a judge would read of a correction, as its vectors hold it.
_TEXT = f"{_meta('feedback_comment')}, {_meta('feedback_value')}"
_SET_VECTORS_QUERY = (
    f"SELECT id, {_meta('feedback_id')}, {_TEXT} FROM {FEEDBACK_TABLE_NAME}"
    " WHERE deleted = 0 AND eval_id = %(eval_id)s"
    f" AND {_meta('organization_id')} = %(organization_id)s"
    f" AND ({_meta('feedback_id')}, {_meta('feedback_revision')}) IN %(pairs)s"
)
_REVISIONS_QUERY = (
    f"SELECT {_meta('feedback_id')},"
    f" groupUniqArray(tuple({_meta('feedback_revision')}, {_TEXT}))"
    f" FROM {FEEDBACK_TABLE_NAME}"
    " WHERE deleted = 0 AND eval_id = %(eval_id)s"
    f" AND {_meta('organization_id')} = %(organization_id)s"
    f" AND {_meta('feedback_id')} IN %(feedback_ids)s"
    " AND has(metadata.key, 'feedback_revision')"
    f" GROUP BY {_meta('feedback_id')}"
)


class CalibrationUnavailable(Exception):
    """The set could not be searched. That is not the same as "nothing similar"."""


class FrozenFewShots(list):
    """Few-shot content blocks with the record of the search that chose them.

    ``calibration`` names the published set and the corrections that were shown. Its
    ``set`` is None for corrections of the live search (``live_few_shots``). It is
    None itself when no correction was found and the template has no published set, or
    when the set could not be read, which ``evidence_gaps`` then says. ``missing``
    counts the corrections of the set that were deleted or edited since, and is None
    when the search ended before that was known.
    """

    def __init__(
        self,
        blocks: Iterable[Any] = (),
        example_count: int = 0,
        *,
        calibration: dict[str, Any] | None = None,
        evidence_gaps: Iterable[str] = (),
    ):
        super().__init__(blocks)
        self.example_count = example_count
        self.calibration = calibration
        self.evidence_gaps = list(evidence_gaps)


def calibration_ids(
    eval_template_id: Any, organization_id: Any, workspace_id: Any = None
) -> EvalCalibrationSet | None:
    """The newest published set of this organization for this template, or None.

    A set covers the whole organization. ``workspace_id`` does not choose the set:
    the search in it keeps to the workspace, as the live search does.
    """
    return (
        EvalCalibrationSet.objects.filter(
            eval_template_id=eval_template_id,
            organization_id=organization_id,
            published_at__isnull=False,
        )
        .order_by("-version")
        .first()
    )


def frozen_few_shots(
    *,
    eval_template_id: Any,
    organization_id: Any,
    workspace_id: Any,
    inputs: Sequence[Any],
    input_cols: Sequence[str],
    only: Collection[Any] | None = None,
    workspace_required: bool = False,
    dataset_id: Any = None,
) -> FrozenFewShots | None:
    """The examples for one run of an agent judge, or None where the live search
    applies: on a legacy engine, and for a template without a published set.

    ``only`` narrows the set to these corrections (an optimizer's own dataset).
    """
    if not agent_engine_groups.agent_judge_is_v2(organization_id):
        return None

    record: dict[str, Any] | None = None
    search = None
    try:
        chosen = calibration_ids(eval_template_id, organization_id, workspace_id)
        if chosen is None:
            return None
        record = {
            "set": str(chosen.id),
            "version": chosen.version,
            "used": [],
            "missing": None,
        }
        revisions = chosen.revisions
        if only is not None:
            allowed = {str(feedback_id) for feedback_id in only}
            revisions = {key: rev for key, rev in revisions.items() if key in allowed}
        search = _FrozenSearch(revisions, eval_template_id, organization_id)
        record["missing"] = search.missing_count()
        if workspace_required and not workspace_id:
            raise CalibrationUnavailable("the run has no workspace to search in")
        examples = search.nearest(inputs, input_cols, workspace_id)
        blocks = search.written_out(examples, input_cols, dataset_id)
    except Exception as exc:  # noqa: BLE001 - the run goes on without examples and says so
        logger.warning(
            "calibration_search_failed",
            eval_template_id=str(eval_template_id),
            calibration_set_id=record and record["set"],
            error_type=type(exc).__name__,
        )
        return FrozenFewShots(calibration=record, evidence_gaps=[UNAVAILABLE])
    finally:
        if search is not None:
            search.close()
    record["used"] = [example[0]["feedback_id"] for example in examples]
    return FrozenFewShots(blocks, len(examples), calibration=record)


def live_few_shots(blocks: Any, examples: Sequence[Any], organization_id: Any) -> Any:
    """What the live search found, and for a v2 judge the record of it.

    ``blocks`` are the examples as they are shown and ``examples`` the corrections
    they were written from. On a legacy engine ``blocks`` go back as they are.
    """
    if not agent_engine_groups.agent_judge_is_v2(organization_id):
        return blocks
    if not blocks:
        return FrozenFewShots()
    from ee.evals.llm.agent_evaluator.context.first_message import (
        count_feedback_examples,
    )

    # The old formatter stops at a correction that lacks one of today's inputs, and
    # returns what it has. The record names only what was shown.
    texts = [block["text"] for block in blocks if block.get("type") == "text"]
    shown = examples[: count_feedback_examples(texts)]
    used = [example[0].get("feedback_id") for example in shown]
    record = {
        "set": None,
        "version": None,
        "used": [feedback_id for feedback_id in used if feedback_id],
        "missing": None,
    }
    return FrozenFewShots(blocks, len(shown), calibration=record)


def joined_few_shots(first: Any, second: Any) -> FrozenFewShots:
    """Two searches of one run over the same set, as one list with one record."""
    parts = (first, second)
    # Both lists open with the same instruction block; keep it once.
    blocks = [*first, *(second[1:] if first else second)]
    records = [
        record for part in parts if (record := getattr(part, "calibration", None))
    ]
    calibration = None
    if records:
        counts = [record["missing"] for record in records]
        used = [feedback_id for record in records for feedback_id in record["used"]]
        calibration = {
            **records[0],
            "used": list(dict.fromkeys(used)),
            "missing": None if None in counts else counts[0],
        }
    gaps = [gap for part in parts for gap in getattr(part, "evidence_gaps", ())]
    return FrozenFewShots(
        blocks,
        sum(getattr(part, "example_count", 0) for part in parts),
        calibration=calibration,
        evidence_gaps=dict.fromkeys(gaps),
    )


def _current_texts(
    feedback_ids: Iterable[str], eval_template_id: Any, organization_id: Any
) -> dict[str, tuple[str, str]]:
    """Comment and value of the corrections that still exist.

    The vector store alone cannot say that a correction is current. A delete removes
    its vectors as best effort, and an edit writes new ones after the text is saved:
    when that fails, the vectors with the old text stay.
    """
    return {
        str(feedback_id): (str(comment), str(value))
        for feedback_id, comment, value in Feedback.no_workspace_objects.filter(
            id__in=list(feedback_ids),
            eval_template_id=eval_template_id,
            organization_id=organization_id,
        ).values_list("id", "explanation", "value")
    }


def _is_current(stored: Iterable[Any], current: tuple[str, str] | None) -> bool:
    """Whether a vector says what the correction says today.

    A new verdict without a new comment (playground) stores a vector without one,
    while the correction keeps its earlier comment. Nothing old is shown then. Vectors
    of before January 2027 hold the texts without most of their signs.
    """
    comment, value = stored
    return (
        current is not None
        and value in (current[1], sanitize_sql_value(current[1]))
        and comment in (current[0], sanitize_sql_value(current[0]), str(None), "")
    )


def feedback_vector_revisions(
    feedback_ids: Iterable[Any], *, eval_template_id: Any, organization_id: Any
) -> dict[str, str]:
    """The revision of each correction's live vectors, without their text.

    A correction with no vector is left out, and so are the two ways an edit can fail:
    vectors that still hold the old text, and two live revisions, where the older
    text must not win.
    """
    from clickhouse_driver.errors import ErrorCodes, ServerException

    found: dict[str, str] = {}
    db = ClickHouseVectorDB()
    try:
        for batch in _batches([str(feedback_id) for feedback_id in feedback_ids]):
            texts = _current_texts(batch, eval_template_id, organization_id)
            rows = db.execute_read(
                _REVISIONS_QUERY,
                {
                    "eval_id": str(eval_template_id),
                    "organization_id": str(organization_id),
                    "feedback_ids": tuple(batch),
                },
            )
            for key, stored in rows:
                revision, *text = stored[0]
                if len(stored) == 1 and _is_current(text, texts.get(key)):
                    found[key] = revision
    except ServerException as exc:
        # The first stored vector creates the table: without it there are none.
        if exc.code != ErrorCodes.UNKNOWN_TABLE:
            raise
    finally:
        db.close()
    return found


def _batches(values: Iterable[Any]) -> Iterator[list[Any]]:
    rest = iter(values)
    while batch := list(islice(rest, ID_BATCH_SIZE)):
        yield batch


class CalibrationFeedbackVectorDB(DatasetFeedbackVectorDB):
    """The vectors of one set: its corrections, each in the revision it names and with
    the text it has today (``texts``).

    A failed query raises here. The inherited search prints the error and returns
    nothing, which reads as "nothing similar".
    """

    def __init__(
        self,
        revisions: Mapping[str, str],
        organization_id: Any,
        texts: Mapping[str, tuple[str, str]],
    ):
        super().__init__(revisions)
        self.revisions = dict(revisions)
        self.organization_id = str(organization_id)
        self.texts = texts
        # Corrections of the set that still have their vectors.
        self.found: set[str] = set()

    def feedback_vector_ids(self, eval_id: Any) -> list[str]:
        eval_key = str(eval_id)
        if eval_key not in self._vector_ids_by_eval:
            rows: list[Any] = []
            for batch in _batches(self.revisions.items()):
                rows += self.execute_read(
                    _SET_VECTORS_QUERY,
                    {
                        "eval_id": eval_key,
                        "organization_id": self.organization_id,
                        "pairs": tuple(batch),
                    },
                )
            current = {
                str(vector_id): feedback_id
                for vector_id, feedback_id, *text in rows
                if _is_current(text, self.texts.get(feedback_id))
            }
            self.found.update(current.values())
            self._vector_ids_by_eval[eval_key] = list(current)
        return self._vector_ids_by_eval[eval_key]

    def vector_similarity_search(
        self,
        table_name: str,
        query_vector: list[float],
        filter_by: dict[str, str] | None = None,
        metadata_column_not_null: str | None = None,
        eval_id: str | None = None,
        top_k: int = 5,
        syn_data_flag=False,
    ):
        if table_name != FEEDBACK_TABLE_NAME or not eval_id or syn_data_flag:
            return []
        params: dict[str, Any] = {
            "vector": [float(value) for value in query_vector],
            "input": metadata_column_not_null,
            "limit": top_k,
        }
        scope = ""
        for index, (key, value) in enumerate((filter_by or {}).items()):
            params |= {f"key_{index}": key, f"value_{index}": str(value)}
            scope += (
                f" AND metadata.value[indexOf(metadata.key, %(key_{index})s)]"
                f" = %(value_{index})s"
            )
        # The id decides between equal distances before LIMIT cuts. Otherwise the
        # order of the rows on disk would, and a merge in the background would
        # change the examples of an unchanged set.
        query = (
            "SELECT id, vector, metadata.key, metadata.value,"
            " cosineDistance(vector, %(vector)s) AS distance,"
            f" {_meta('feedback_id')} AS feedback_id"
            f" FROM {FEEDBACK_TABLE_NAME}"
            " WHERE deleted = 0 AND id IN %(ids)s"
            " AND isNotNull(metadata.value[indexOf(metadata.key, %(input)s)])"
            f"{scope}"
            " ORDER BY distance ASC, feedback_id ASC, id ASC LIMIT %(limit)s"
        )
        rows: list[Any] = []
        for batch in _batches(self.feedback_vector_ids(eval_id)):
            rows += self.execute_read(query, {**params, "ids": tuple(batch)})
        rows.sort(key=lambda row: (row[4], row[5], str(row[0])))
        return [
            (vector_id, vector, dict(zip(keys, values, strict=False)), distance)
            for vector_id, vector, keys, values, distance, _ in rows[:top_k]
        ]


class _FrozenSearch(EmbeddingManager):
    """``retrieve_avg_rag_based_examples`` over one set, with every failure raised.

    The inherited one logs a failed embedding or query and goes on with less, so a
    judge would get other examples, or none, without a word about it.
    """

    db_client: CalibrationFeedbackVectorDB

    def __init__(
        self, revisions: Mapping[str, str], eval_template_id: Any, organization_id: Any
    ):
        super().__init__()
        self.db_client.close()
        self.eval_template_id = str(eval_template_id)
        self.organization_id = str(organization_id)
        self.set_size = len(revisions)
        texts = _current_texts(revisions, eval_template_id, organization_id)
        self.db_client = CalibrationFeedbackVectorDB(
            {key: rev for key, rev in revisions.items() if key in texts},
            organization_id,
            texts,
        )

    def missing_count(self) -> int:
        self.db_client.feedback_vector_ids(self.eval_template_id)
        return self.set_size - len(self.db_client.found)

    def nearest(
        self, inputs: Sequence[Any], input_cols: Sequence[str], workspace_id: Any
    ) -> list[list[dict[str, Any]]]:
        """The metadata of the nearest corrections, one entry for each input."""
        if not inputs or not self.db_client.feedback_vector_ids(self.eval_template_id):
            return []
        if not self.text_embeddings_available():
            raise CalibrationUnavailable("model serving is not available")
        self.input_types = self.inputs_type_list(inputs)
        found: dict[Any, dict[str, Any]] = {}
        for value, column, kind in zip(
            inputs, input_cols, self.input_types, strict=False
        ):
            # Stored feedback embeds text as str(value); match it.
            if kind == "text" and not isinstance(value, str):
                if is_empty_value(value):
                    continue
                value = str(value)
            scope = {"input_type": kind, "organization_id": self.organization_id}
            if workspace_id:
                scope["workspace_id"] = str(workspace_id)
            rows = [
                row
                for row in self.db_client.vector_similarity_search(
                    FEEDBACK_TABLE_NAME,
                    self._embed(kind, value),
                    scope,
                    str(column),
                    self.eval_template_id,
                    _ROWS_PER_INPUT,
                )
                if row[-1] <= embedding_manager._TENANT_DEFAULT_COLUMN_THRESHOLD
            ]
            if rows:
                found[value] = {row[-2]["item_id"]: row for row in rows}
        return self.get_top_common_items(found, _EXAMPLES)

    def written_out(
        self,
        examples: list[list[dict[str, Any]]],
        input_cols: Sequence[str],
        dataset_id: Any,
    ) -> list[Any]:
        """The examples as content blocks, all with the same inputs.

        A correction can have been given without one of today's inputs, an optional
        one for instance. That input is then left out of all of them.
        """
        if not examples:
            return []
        shown = [
            (str(column), kind)
            for column, kind in zip(input_cols, self.input_types or [], strict=False)
            if all(example[0].get(str(column)) is not None for example in examples)
        ]
        self.input_types = [kind for _, kind in shown]
        blocks: list[Any] = process_feedback_examples_safely(
            self,
            examples,
            inputs=[column for column, _ in shown],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=self.organization_id,
            dataset_id=dataset_id,
        )
        # When an image cannot be copied, the formatter logs that and returns what
        # it has so far. The record would name corrections that nobody was shown.
        for_each = 1 + sum(_BLOCKS.get(kind, 0) for kind in self.input_types)
        if len(blocks) != 1 + for_each * len(examples):
            raise CalibrationUnavailable("the examples could not be written out")
        return blocks

    def _embed(self, kind: str, value: Any) -> Any:
        if kind == "text":
            vector = embedding_manager.model_manager.text_model(value)
        elif kind == "audio":
            vector = self.get_audio_query_embedding(kind, value)
        else:
            vector = self.get_image_query_embedding(kind, value)
        if vector is None or not len(vector):
            raise CalibrationUnavailable(f"no embedding for an input of type {kind}")
        return vector

    def get_top_common_items(
        self, results_dict: Mapping[Any, Mapping[str, Any]], top_k: int
    ) -> list[list[dict[str, Any]]]:
        """As inherited, with the correction's id between equal mean distances. The
        inherited order there is that of a Python set, which differs by process."""
        searches = list(results_dict.values())
        if not searches:
            return []

        def rank(item_id: str) -> tuple[float, str]:
            rows = [rows_by_item[item_id] for rows_by_item in searches]
            mean = sum(row[-1] for row in rows) / len(rows)
            return mean, rows[0][-2]["feedback_id"]

        common = set(searches[0]).intersection(*searches[1:])
        return [
            [rows_by_item[item_id][-2] for rows_by_item in searches]
            for item_id in sorted(common, key=rank)[:top_k]
        ]


__all__ = [
    "UNAVAILABLE",
    "CalibrationFeedbackVectorDB",
    "FrozenFewShots",
    "calibration_ids",
    "feedback_vector_revisions",
    "frozen_few_shots",
    "joined_few_shots",
    "live_few_shots",
]
