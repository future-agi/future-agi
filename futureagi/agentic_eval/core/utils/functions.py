import ast
import base64
import io
import json
import mimetypes
import os
import re
import traceback
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

import filetype
import requests
import structlog
from PIL import Image
from pydantic import BaseModel
from tenacity import retry, stop_after_attempt, wait_random_exponential

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, safe_fetch

logger = structlog.get_logger(__name__)

try:
    from ee.prompts.eval_prompts import (
        apply_fixes_prompt,
        combine_subcriterias_prompt,
        eval_prompt,
        eval_subcriteria_prompt,
        generate_correct_answer_prompt,
        generate_fixes_for_answer_prompt,
        qualitative_eval_parameter_prompt_v2,
        qualitative_eval_parameter_prompt_v3,
        score_prompt,
        summary_judgement_prompt,
        summary_judgement_prompt_ragrank,
        summary_judgement_prompt_ragrank_v2,
    )
except ImportError:
    apply_fixes_prompt = ""
    combine_subcriterias_prompt = ""
    eval_prompt = ""
    eval_subcriteria_prompt = ""
    generate_correct_answer_prompt = ""
    generate_fixes_for_answer_prompt = ""
    qualitative_eval_parameter_prompt_v2 = ""
    qualitative_eval_parameter_prompt_v3 = ""
    score_prompt = ""
    summary_judgement_prompt = ""
    summary_judgement_prompt_ragrank = ""
    summary_judgement_prompt_ragrank_v2 = ""

model_name = "anthropic"
_MEDIA_DOWNLOAD_TIMEOUT_SECONDS = 30
# Largest media body fetched for a model call (the audio upload limit,
# tfc.utils.storage.MAX_AUDIO_FILE_SIZE).
_MEDIA_DOWNLOAD_MAX_BYTES = 50 * 1024 * 1024
# Leading bytes fetched to sniff a URL's media type in ``detect_input_type``.
_URL_SNIFF_BYTES = 8192
# Statuses whose body is the start of the object: a full answer, or the range
# asked for.
_URL_SNIFF_OK_STATUSES = frozenset({200, 206})
_MAX_MEDIA_DOWNLOAD_BYTES = 50 * 1024 * 1024


def _sniff_url(url: str) -> tuple[int, bytes, str]:
    """The status, leading bytes and lower-cased Content-Type of ``url``.

    Fetched through the URL guard (``safe_fetch``): the connection goes to the
    address that was checked, every redirect hop is checked again, and no hop
    connects to a private, link-local or metadata address, or to a storage
    endpoint's address (``media_refuse_address``). A refused URL raises
    ``SsrfBlocked`` before anything is sent.

    Only the first ``_URL_SNIFF_BYTES`` are asked for, so the whole object is
    never pulled. The body of a server that ignores the range is cut there and
    the connection closed; no second request is made, since such a server often
    answers only GET.
    """
    response = safe_fetch(
        url,
        method="GET",
        timeout=_MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
        total_timeout=_MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
        max_bytes=_URL_SNIFF_BYTES,
        truncate_at_max_bytes=True,
        headers={"Range": f"bytes=0-{_URL_SNIFF_BYTES - 1}"},
        refuse_address=media_refuse_address(url),
    )
    content = response.content[:_URL_SNIFF_BYTES]
    content_type = response.headers.get("Content-Type", "").lower()
    return response.status_code, content, content_type


# What a link leads to that is read and not looked at or listened to.
_PAGE_TYPES = frozenset(
    {
        "application/json",
        "application/ld+json",
        "application/rss+xml",
        "application/xhtml+xml",
        "application/xml",
    }
)


# A text that somebody keeps as a file, by the end of its address.
_TEXT_FILE_ENDS = (".txt", ".csv", ".json", ".xml", ".md")


class UnreadLink(str):
    """The type of a link, or of a list with links, to what a judge is not given. For
    everybody who asks what the value is, it is the "text" or "file" it reads.

    ``is_file``: a film, a picture or a document is behind it, and not just a page.
    """

    is_file: bool

    def __new__(cls, media_type: str, is_file: bool = False) -> "UnreadLink":
        value = super().__new__(cls, media_type)
        value.is_file = is_file
        return value

    def __reduce__(self) -> tuple[type["UnreadLink"], tuple[str, bool]]:
        return type(self), (str(self), self.is_file)


# The link itself is the value: an agent's source, a search result.
_PAGE = UnreadLink("text", is_file=False)
# Video is not an eval modality; the URL is kept as text.
_FILM = UnreadLink("text", is_file=True)
_DOCUMENT = UnreadLink("file", is_file=True)
# Nobody knows what was behind it.
_DEAD_LINK = UnreadLink("file", is_file=False)
# A file whose host has no address: no judge gives a verdict on it.
_LOST_FILE = UnreadLink("file", is_file=True)
# A link whose host gave no answer. That can be over in a minute, so it ends no run.
_NO_ANSWER = UnreadLink("text", is_file=True)


def type_of_dead_link(value: str) -> UnreadLink:
    """What a value is that begins with a link nobody could open. A verdict on the
    address of a recording is no verdict on it. With other words behind the link it is
    a text, but it can also be the name of a file without an end: the judge is told."""
    from agentic_eval.core.utils.linked_files import is_link_to_a_file

    return _DEAD_LINK if is_link_to_a_file(value) else _PAGE


def type_of_unanswered_link(value: str, *, no_such_host: bool) -> UnreadLink:
    """What a value is that begins with a link whose host did not answer: a timeout, a
    refused connection, a name that nobody knows. Every judge is told so. A link that
    names a file and whose host cannot be found ends the run."""
    from agentic_eval.core.utils.linked_files import (
        in_our_storage,
        is_link_to_a_file,
        names_a_file,
    )

    if not is_link_to_a_file(value):
        return _PAGE
    if no_such_host and (
        in_our_storage(value) or any(map(names_a_file, (value, *value.split())))
    ):
        return _LOST_FILE
    return _NO_ANSWER


def ends_the_run(value: Any, media_type: Any) -> bool:
    """Whether no judge may give a verdict on ``value``: a link to a file that cannot be
    got. Where its host cannot be found, also in quotes and as a list of such links."""
    if str(media_type).lower() != "file":
        return False
    return media_type is _LOST_FILE or (
        isinstance(value, str) and value.startswith(("http://", "https://"))
    )


def _type_of_list(items: list, types: list, media_type: str) -> str:
    """``media_type`` of a list that is not sent as media, marked when it holds links."""
    unread = [
        kind
        for item, kind in zip(items, types, strict=True)
        if isinstance(item, str)
        and item.strip().lower().startswith(("http://", "https://"))
        and (isinstance(kind, UnreadLink) or kind != "text")
    ]
    if not unread:
        return media_type
    # A type that is no mark is the picture or recording that the link leads to.
    return UnreadLink(
        media_type,
        is_file=any(getattr(kind, "is_file", kind is not None) for kind in unread),
    )


def tells_of_unread_link(value: Any, media_type: Any) -> bool:
    """Whether a judge must hear that it has only the address of what ``value`` leads
    to. ``media_type`` is what ``detect_input_type`` says of it.

    A single link to a page used to be refused. A list of such links never was, nor a
    link with a blank in front or in quotes: those are judged as the text they are, and
    only a file is worth a word.
    """
    return isinstance(media_type, UnreadLink) and (
        media_type.is_file
        or (isinstance(value, str) and value.startswith(("http://", "https://")))
    )


def _is_text_document(url: str, header_type: str) -> bool:
    """Whether the text behind ``url`` is a document that somebody uploaded or named,
    and not a page. A verdict on the address of a contract is no verdict on it. A
    README.md that a site shows as a page is a page."""
    from agentic_eval.core.utils.linked_files import in_our_storage

    path = url.strip().split("?")[0].split("#")[0].lower()
    return (path.endswith(_TEXT_FILE_ENDS) and "html" not in header_type) or (
        in_our_storage(url.strip())
    )


def classify_sniffed_media(
    content: bytes, header_type: str, url: str = ""
) -> str | None:
    """Media type of a fetched ``url`` from its leading bytes, else its Content-Type.

    ``header_type`` is the lower-cased Content-Type ("" when absent). Shared by
    ``detect_input_type`` and callers that sniff a URL they then keep.
    """
    kind = filetype.guess(content)
    if kind is not None:
        if kind.mime.startswith("audio/"):
            return "audio"
        elif kind.mime.startswith("image/"):
            return "image"
        elif kind.mime.startswith("application/pdf"):
            return "pdf"
        elif kind.mime.startswith("video/"):
            return _FILM
        else:
            return _DOCUMENT
    elif header_type:
        if header_type.startswith("audio/"):
            return "audio"
        elif header_type.startswith("image/"):
            return "image"
        elif header_type.startswith("application/pdf"):
            return "pdf"
        elif header_type.startswith("video/"):
            return _FILM
        elif header_type.split(";")[0].strip() in _PAGE_TYPES or (
            header_type.startswith("text/")
        ):
            return _DOCUMENT if _is_text_document(url, header_type) else _PAGE
        else:
            return _DOCUMENT
    logger.info(" ----- KIND IS NONE ----- ")
    return None


def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def get_summary_judgement(client, judgements, images=None):
    chat_conversation = ""
    for idx, judgement in enumerate(judgements):
        chat_conversation += f"""
        <criteria_{idx + 1}> {judgement["criteria"]} </criteria_{idx + 1}> \n <judgement_{idx + 1}>{judgement["judgment"]}</judgement_{idx + 1}>\n\n
    """

    prompt = summary_judgement_prompt.format(chat_conversation=chat_conversation)
    messages = [{"role": "user", "content": prompt}]
    return client._get_completion_content(messages)


def get_summary_judgement_ragrank(client, judgements, images=None):
    query_doc_info = ""
    for idx, judgement in enumerate(judgements):
        query_prefix = f"<subquery_{idx + 1}>"
        query_suffix = f"<subquery_{idx + 1}>"
        doc_info = ""
        for doc_idx, docs in enumerate(judgement):
            doc_info = (
                doc_info
                + "\n"
                + f"<doc_{doc_idx}>"
                + docs["relevancy_explanation"]
                + f"<doc_{doc_idx}>"
                + "\n"
            )
        query_doc_info = query_doc_info + query_prefix + doc_info + query_suffix + "\n"

    prompt = summary_judgement_prompt_ragrank.format(query_doc_info=query_doc_info)
    messages = [{"role": "user", "content": prompt}]
    return client._get_completion_content(messages)


def format_output(idx, subquery, documents):
    output = ""
    output += f"SUBQUERY_{idx} : {subquery}\n"
    output += f"SUBQUERY_{idx}-DOCUMENT RELEVANCY :\n\n"
    output += "{\n"
    for doc in documents:
        output += f'  "document no": {doc["document_no"]},\n'
        output += f'  "information gained": {doc["information_gained"]},\n'
        output += f'  "relevancy": {doc["relevancy"]},\n'
        output += f'  "relevancy_explanation": "{doc["relevancy_explanation"]}",\n'
        output += '  "relevancy of dependent subqueries": {},\n\n'
    output += "}\n"

    return output


def get_summary_judgement_ragrank_v2(
    client, judgements, question, context, subqueries, images=None
):
    subquery_relevance_info = ""
    for idx, (subquery, judgement) in enumerate(
        zip(subqueries, judgements, strict=False)
    ):
        try:
            subquery_relevance_info = subquery_relevance_info + format_output(
                idx, subquery["subquery"], judgement
            )
        except Exception:
            pass

    ranked_context = [
        f"Document{idx + 1}: {doc} , Rank: {idx + 1}" for idx, doc in enumerate(context)
    ]
    prompt = summary_judgement_prompt_ragrank_v2.format(
        query=question,
        context="\n".join(ranked_context),
        subquery_relevance_info=subquery_relevance_info,
    )
    messages = [{"role": "user", "content": prompt}]
    return client._get_completion_content(messages)


def expand_eval_instructions(client, eval_instructions, prompt=None):
    messages = [
        {
            "role": "user",
            "content": (
                eval_prompt.format(eval_instructions=eval_instructions)
                if not prompt
                else prompt
            ),
        }
    ]

    return client._get_completion_content(messages)


def calculate_score(client, judgment, criteria=None, prompt=None, only_score=False):
    messages = [
        {
            "role": "user",
            "content": (
                score_prompt.format(judgment=judgment.strip()) if not prompt else prompt
            ),
        }
    ]
    try:
        response = client._get_completion_content(messages)
        grade = json.loads(response)["summary"]
        score = {"good": 1, "very good": 2, "bad": -1, "very bad": -2}.get(
            grade.lower(), 0
        )
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse JSON response: {e}")
        score = 0
    except KeyError as e:
        logger.error(f"Missing 'summary' key in response: {e}")
        score = 0
    except EmptyCompletionError:
        raise
    except Exception as e:
        logger.exception(f"Unexpected error in calculate_score: {e}")
        score = 0

    if only_score:
        return score
    return {"score": score, "judgment": judgment}


def encoded_images(image_paths):
    images = []
    for image_path in image_paths:
        encoded_image = encode_image(image_path)
        images.append(encoded_image)

    return images


def save_images(image_bytes, file_path):
    # Create an in-memory stream
    image_stream = io.BytesIO(image_bytes)
    # Create Pillow Image object
    img = Image.open(image_stream)
    # Save the image as JPEG
    img.save(file_path, "JPEG")
    return file_path


def normalize_val(old_range, new_range, old_value):
    return (old_value - old_range[0]) * (new_range[1] - new_range[0]) / (
        old_range[1] - old_range[0]
    ) + new_range[0]


def format_conversation(conversation):
    formatted_lines = []
    for message in conversation:
        role = "User" if message["role"] == "user" else "Model"
        content = message["content"]
        formatted_lines.append(f"{role}: {content}")

    return "\n".join(formatted_lines)


def execute_with_concurrent_future_pool(func, args_list, pool_size=50):
    """
    Executes a function with the given arguments using a thread pool.

    Args:
    - func: The function to execute.
    - args_list: A list of argument tuples to pass to the function.
    - pool_size: The number of threads in the thread pool (default: 50).

    Returns:
    - A list of results returned by the function.
    """
    results = []

    # Initialize the thread pool with the specified number of threads
    with ThreadPoolExecutor(max_workers=pool_size) as executor:
        # Submit tasks to the executor
        future_to_args = {executor.submit(func, *args): args for args in args_list}
        # Collect results as they complete
        for future in as_completed(future_to_args):
            try:
                result = future.result()
                results.append(result)
            except Exception as e:
                logger.exception(f"Error retrieving result: {e}")

    return results


def camel_or_snake_to_normal(text):
    # Convert camelCase to spaces
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    # Convert snake_case to spaces
    text = text.replace("_", " ")
    # Capitalize the first letter
    return text.lower()


def get_qualitative_eval_parameter_prompt_v2(llm_client, criteria, prompt=None):
    messages = [
        {
            "role": "user",
            "content": (
                qualitative_eval_parameter_prompt_v2.format(criteria=criteria)
                if not prompt
                else prompt
            ),
        },
    ]

    return llm_client._get_completion_content(messages)


def get_score_from_subcriterias(client, subcriteria, chat_history):
    messages = [
        {
            "role": "user",
            "content": eval_subcriteria_prompt.format(
                subcriteria=subcriteria, chat_history=chat_history
            ),
        }
    ]
    return json.loads(client._get_completion_content(messages))


def get_criteria_judegement_score(eval_instructions, results):
    if isinstance(eval_instructions[0], list):
        total_score = sum(
            result["score"] * weight[1]
            for result, weight in zip(results, eval_instructions, strict=False)
        )
        judgments = [
            {"criteria": instruction[0], "judgment": result["judgment"]}
            for instruction, result in zip(eval_instructions, results, strict=False)
        ]
    else:
        total_score = sum(result["score"] for result in results)
        judgments = [
            {"criteria": instruction, "judgment": result["judgment"]}
            for instruction, result in zip(eval_instructions, results, strict=False)
        ]

    return total_score, judgments


def get_criteria_judegement_score_ragrank(results):
    total_score = sum(result["score"] for result in results)
    judgments = [{"judgment": result["judgment"]} for result in results]

    return total_score, judgments


def eval_instruction_process_data_format(data):
    # Regular expression patterns
    result = []
    for item in data:
        try:
            # Try to convert the string representation of a list to an actual list
            parsed_item = ast.literal_eval(item)

            # Check if the parsed item is a list with two elements
            if isinstance(parsed_item, list) and len(parsed_item) == 2:
                string_part = parsed_item[0]  # The string part
                number_part = float(
                    parsed_item[1]
                )  # Convert the number part to a float
                result.append([string_part, number_part])
            else:
                result.append(
                    item
                )  # If not a list of two elements, append the original item

        except (ValueError, SyntaxError):
            # If it's not a string representation of a list, append it as is
            result.append(item)

    return result


def generate_correct_answer(
    client, chat_history, criteria, evaluation, original_response
):
    messages = [
        {
            "role": "user",
            "content": generate_correct_answer_prompt.format(
                chat_history=chat_history,
                criteria=criteria,
                evaluation=evaluation,
                original_response=original_response,
            ),
        }
    ]

    return client._get_completion_content(messages)


def generate_summary(client, text, quality):
    if quality == "good":
        prompt = (
            f"Provide an accurate and concise summary of the following text:\n\n{text}"
        )
    elif quality == "bad":
        prompt = f"Provide a summary of the following text, but intentionally make it inaccurate or incomplete:\n\n{text}"
    else:
        prompt = f"Provide a summary of the following text with mixed quality - some parts accurate, some inaccurate:\n\n{text}"

    messages = [
        {
            "role": "user",
            "content": prompt,
        },
    ]

    return client._get_completion_content(messages)


def generate_fixes_for_answer(client, answer, evaluation, chat_history):
    messages = [
        {
            "role": "user",
            "content": generate_fixes_for_answer_prompt.format(
                answer=answer, evaluation=evaluation, chat_history=chat_history
            ),
        }
    ]

    return client._get_completion_content(messages)


def apply_fixes_to_answer(client, answer, fixes, chat_history, evaluation):
    messages = [
        {
            "role": "user",
            "content": apply_fixes_prompt.format(
                answer=answer,
                fixes=fixes,
                chat_history=chat_history,
                evaluation=evaluation,
            ),
        }
    ]
    return client._get_completion_content(messages)


def generate_combined_criteria(client, user_defined_criterias):
    # convert the criterias into a bulleted list string using numbers
    user_defined_criterias = "\n".join(
        [f"{i + 1}. {criteria}" for i, criteria in enumerate(user_defined_criterias)]
    )
    messages = [
        {
            "role": "user",
            "content": qualitative_eval_parameter_prompt_v3.format(
                criterias=user_defined_criterias
            ),
        }
    ]
    response = client._get_completion_content(messages)
    return response


@retry(stop=stop_after_attempt(10), wait=wait_random_exponential(min=1, max=60))
def generate_combined_subcriterias(client, criterias, user_defined_metrics):
    # convert the criterias into a bulleted list string using numbers
    user_defined_metrics = "\n".join(
        [f"{i}. {criteria}" for i, criteria in enumerate(user_defined_metrics)]
    )
    all_criterias = []
    for criteria in criterias:
        for subcriteria, _ in criteria.values():
            all_criterias.append(subcriteria)
    all_criterias = "\n".join(
        [f"{i}. {criteria}" for i, criteria in enumerate(all_criterias)]
    )
    messages = [
        {
            "role": "user",
            "content": combine_subcriterias_prompt.format(
                criterias=all_criterias,
                user_defined_metrics=user_defined_metrics,
            ),
        }
    ]
    return json.loads(client._get_completion_content(messages))


def fetch_media_url(url: str, headers: dict[str, str] | None = None):
    """A caller's media ``url``, fetched through the URL guard
    (``safe_fetch``) like the type sniff: the connection goes to the address
    that was checked, every redirect hop is checked again, no hop connects to
    a private, link-local or metadata address or to a storage endpoint's
    address (``media_refuse_address``), and the body is bounded by
    ``_MEDIA_DOWNLOAD_MAX_BYTES``."""
    return safe_fetch(
        url,
        method="GET",
        headers=headers,
        timeout=_MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
        max_bytes=_MEDIA_DOWNLOAD_MAX_BYTES,
        refuse_address=media_refuse_address(url),
    )


def _is_link_served_media_key(object_key: str | None) -> bool:
    """Whether a key in the platform's own bucket names no organization and is
    served by its link, as the grid shows it: media stored without an owner
    (``tempcust/<uuid>.<ext>``: generated speech and images, media of older
    traces) and a dataset's images and documents. An allowlist: a private
    folder or a new one is never in it."""
    folder, *rest = (object_key or "").split("/")
    if folder == "tempcust":
        return len(rest) == 1 and is_uuid(rest[0].split(".", 1)[0])
    return folder in ("images", "documents") and bool(rest)


def media_refuse_address(url: str) -> Callable[[str, int], bool] | None:
    """``safe_fetch``'s ``refuse_address`` for a caller's media ``url``: the
    addresses of the storage endpoints (``storage_endpoint_address``).

    None for the link of a media object in our own bucket on a self-hosted
    endpoint, which would be refused for its own address. An operator who gives
    the store a public address serves media by that link, so it is fetched as a
    browser does, without our credentials. A private address, a private folder
    and any other name for the endpoint are still refused."""
    from tfc.utils.storage import UPLOAD_BUCKET_NAME, _media_namespace
    from tfc.utils.storage_client import (
        _host_form,
        _shared_provider_host,
        extract_object_key,
        storage_endpoint_address,
    )

    object_key = extract_object_key(url, UPLOAD_BUCKET_NAME)
    if (
        object_key
        and not _shared_provider_host(_host_form(urlparse(url).hostname) or "")
        and (
            _is_link_served_media_key(object_key)
            or _media_namespace(object_key.split("/"))
        )
    ):
        return None
    return storage_endpoint_address


def read_media_url(
    url: str, organization_id: object, headers: dict[str, str] | None = None
) -> tuple[bytes, str]:
    """The body and content type of a caller's media ``url``.

    A URL into the platform's own bucket (a self-hosted MinIO recording, for
    example) is read by key with the storage client, and only when the key
    belongs to ``organization_id`` (``read_own_storage_media``). The exception
    is a key whose link is all a reader needs (``_is_link_served_media_key``).
    It is downloaded by that link, without the platform's credentials, as the
    type sniff already does; only on the endpoint of a self-hosted store is it
    read by key, for any reader. A recording filed under a voice provider's call
    id, which names nobody (``is_unowned_recording_key``), is only ever
    downloaded by its link. Any other URL goes through ``fetch_media_url``, and
    an answer other than 2xx raises."""
    from tfc.utils.storage import (
        UPLOAD_BUCKET_NAME,
        _read_own_storage_object,
        is_unowned_recording_key,
        names_own_storage,
        read_own_storage_media,
    )
    from tfc.utils.storage_client import (
        STORAGE_BACKEND,
        _host_form,
        _shared_provider_host,
        extract_object_key,
    )

    if names_own_storage(url):
        content_type = mimetypes.guess_type(urlparse(url).path)[0]
        object_key = extract_object_key(url, UPLOAD_BUCKET_NAME)
        link_served = _is_link_served_media_key(object_key)
        if not link_served and not is_unowned_recording_key(object_key):
            body = read_own_storage_media(url, organization_id)
            return body, content_type or "application/octet-stream"
        host = _host_form(urlparse(url).hostname) or ""
        if (
            link_served
            and STORAGE_BACKEND == "minio"
            and not _shared_provider_host(host)
        ):
            # A self-hosted endpoint is often on a private address, which the
            # URL guard refuses, so what its link serves is read with the
            # storage client.
            body = _read_own_storage_object(url, UPLOAD_BUCKET_NAME)
            if content_type is None:
                # A dataset's keys have no extension.
                kind = filetype.guess(body)
                content_type = kind.mime if kind is not None else None
            return body, content_type or "application/octet-stream"
    response = fetch_media_url(url, headers=headers)
    if not 200 <= response.status_code < 300:
        raise ValueError(f"Media download returned {response.status_code}")
    content_type = response.headers.get("Content-Type", "application/octet-stream")
    return bytes(response.content), content_type


def download_image_to_base64(url):
    # SSRF-guarded image download (refuses private/IMDS and own storage endpoints)
    response = fetch_media_url(url)

    # Check if the request was successful
    if response.status_code == 200:
        # Get the content type from the response header
        content_type = (
            (response.headers.get("Content-Type", "") or "")
            .split(";")[0]
            .strip()
            .lower()
        )

        # Ensure the media type is 'image/jpeg'
        if content_type == "image/jpeg":
            # Encode the image content to base64
            image_base64 = base64.b64encode(response.content).decode("utf-8")

            return image_base64
        else:
            raise ValueError(
                f"Unexpected media type: {content_type}. Expected 'image/jpeg'."
            )
    else:
        raise Exception(
            f"Failed to download image. Status code: {response.status_code}"
        )


def download_audio_to_base64(url):
    response = fetch_media_url(url)
    if response.status_code == 200:
        audio_base64 = base64.b64encode(response.content).decode("utf-8")
        return audio_base64
    else:
        raise Exception(
            f"Failed to download audio. Status code: {response.status_code}"
        )


def parse_llm_str_response(
    json_str: str, output_schema: BaseModel, as_dict=True
) -> dict | BaseModel:
    json_candidates = re.findall(r"\{.*?\}", json_str, re.DOTALL)
    for candidate in json_candidates:
        try:
            parsed_json = json.loads(candidate)
            # Check if the parsed JSON matches the expected schema
            validated_data = output_schema(**parsed_json)
            if as_dict:
                return validated_data.dict()
            else:
                return validated_data
        except (json.JSONDecodeError, ValueError):
            continue
    # return empty if no json found
    return {} if as_dict else output_schema()


def is_uuid(v) -> bool:
    if not isinstance(v, str):
        return False
    try:
        uuid.UUID(v)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def detect_input_type(input_item: Any, *, tells_judge: bool = False) -> dict:
    """
    Detect the type of input (text, image, audio, file) based on content.

    Reachable video URLs remain text: downstream evaluators and embeddings
    receive the URL string, not decoded video or an audio-duration charge.

    Args:
        input_item: The input to analyze. Can be a single value, dict, or list.
                   For lists, detects if all items are of the same media type (e.g., all images).
        tells_judge: The caller tells its judge of each link that could not be read
                   (``tells_of_unread_link``) and asks ``ends_the_run``. For every
                   other caller a link whose host does not answer is a text, and one
                   whose host name cannot be resolved is a blocked link.

    Returns:
        dict: A dictionary with the same structure as input (if input is dict)
              or a simple dict with type information (if input is not dict)
              Values will be replaced with detected types: 'text', 'image', 'images', 'audio', or 'file'
              Returns 'images' for lists of image URLs.
    """

    # Helper function to detect a single item's type
    def detect_single_item(item):
        if isinstance(item, str) and item.startswith('"') and item.endswith('"'):
            item = item[1:-1]  # Strip surrounding double quotes
        # logger.info(f' ----- DETECTING TYPE OF: {item} type: {type(item)} ----- ')
        try:
            # check for URLs first
            if isinstance(item, str) and (
                item.startswith(("http://", "https://"))
                or (urlparse(item).scheme and urlparse(item).netloc)
            ):
                logger.info(" ----- HANDLING URL First Condition----- ")
                # Sniff from the leading bytes only via SSRF-guarded _sniff_url
                # (blocks private/IMDS and own storage endpoints before any socket opens).
                try:
                    status_code, content, header_type = _sniff_url(item)
                except SsrfBlocked as exc:
                    if tells_judge and isinstance(exc, HostNotResolved):
                        return type_of_unanswered_link(item, no_such_host=True)
                    logger.warning("detect_input_type_ssrf_blocked", url=item[:120])
                    raise MediaNotAccessibleError(
                        "Media URL is not accessible (blocked by SSRF policy)"
                    ) from exc
                except (requests.RequestException, ValueError, OSError) as exc:
                    logger.warning(
                        "detect_input_type_no_answer", error_type=type(exc).__name__
                    )
                    if not tells_judge:
                        return "text"
                    return type_of_unanswered_link(item, no_such_host=False)
                if status_code not in _URL_SNIFF_OK_STATUSES:
                    return type_of_dead_link(item)
                return classify_sniffed_media(content, header_type, item)
                # Handle string representation of dictionary

            if (
                isinstance(item, str)
                and item.strip().startswith("{")
                and item.strip().endswith("}")
            ):
                logger.info(
                    " ----- HANDLING STRING REPRESENTATION OF DICTIONARY Second Condition ----- "
                )
                try:
                    # Try to parse as JSON
                    dict_data = json.loads(item)
                    if isinstance(dict_data, dict) and "bytes" in dict_data:
                        # If bytes is stored as a string representation of bytes
                        bytes_str = dict_data["bytes"]
                        if (
                            isinstance(bytes_str, str)
                            and bytes_str.startswith("b'")
                            and "RIFF" in bytes_str
                            and "WAVE" in bytes_str
                        ):
                            return "audio"
                        # Return result of recursive call with the extracted dictionary
                        return detect_single_item(dict_data)
                except json.JSONDecodeError:
                    try:
                        # Try to parse as Python literal
                        dict_data = ast.literal_eval(item)
                        if isinstance(dict_data, dict) and "bytes" in dict_data:
                            return detect_single_item(dict_data)
                    except (ValueError, SyntaxError):
                        pass

            # Direct bytes handling
            if isinstance(item, bytes):
                logger.info(" ----- HANDLING BYTES 3rd Condition ----- ")
                kind = filetype.guess(item)
                if kind is not None:
                    if kind.mime.startswith("audio/"):
                        return "audio"
                    elif kind.mime.startswith("image/"):
                        return "image"
                    elif kind.mime.startswith("application/pdf"):
                        return "pdf"
                    else:
                        return "file"

                # If no specific format detected, default to file
                return "file"

            # Special case for dictionary with bytes and path
            elif isinstance(item, dict) and "bytes" in item:
                logger.info(
                    " ----- HANDLING DICTIONARY WITH BYTES AND PATH 4th Condition ----- "
                )
                bytes_data = item["bytes"]
                if isinstance(bytes_data, bytes):
                    kind = filetype.guess(bytes_data)
                    if kind is not None:
                        if kind.mime.startswith("audio/"):
                            return "audio"
                        elif kind.mime.startswith("image/"):
                            return "image"
                        elif kind.mime.startswith("application/pdf"):
                            return "pdf"
                        else:
                            return "file"
                    return "file"

            # Handle data URIs

            elif isinstance(item, str) and item.startswith("data:"):
                logger.info(" ----- HANDLING DATA URIS 5th Condition ----- ")
                mime_type = item.split(";")[0].split(":")[1].lower()
                if mime_type.startswith("audio/"):
                    return "audio"
                elif mime_type.startswith("image/"):
                    return "image"
                elif mime_type.startswith("application/pdf"):
                    return "pdf"
                return "text"

            elif isinstance(item, str) and is_uuid(item):
                logger.info(" ----- HANDLING UUID STRING Condition ----- ")
                return "knowledge_base"

            # Handle plain strings: now try to detect if the string is Base64-encoded audio.
            elif isinstance(item, str):
                try:
                    logger.info(
                        " ----- HANDLING PLAIN STRINGS AS BASE64 6th Condition ----- "
                    )
                    # Try to handle as base64 encoded data (HTTP(S) URLs were
                    # already handled via SSRF-guarded _sniff_url above).
                    candidate_bytes = base64.b64decode(item, validate=True)
                    kind = filetype.guess(candidate_bytes)
                    if kind is not None:
                        if kind.mime.startswith("audio/"):
                            return "audio"
                        elif kind.mime.startswith("image/"):
                            return "image"
                        elif kind.mime.startswith("application/pdf"):
                            return "pdf"
                        return "file"
                    else:
                        return "text"
                except Exception:
                    pass

                logger.info(
                    " ----- HANDLING PLAIN STRINGS AS TEXT 7th Condition ----- "
                )
                return "text"

            # Default fallback
            logger.info(" ----- DEFAULT FOR OTHER TYPES 8th Condition ----- ")
            return "text"

        except ImportError:
            # Fallback if required libraries are not available
            bytes_data = None
            if isinstance(item, dict) and "bytes" in item:
                bytes_data = item["bytes"]
            elif isinstance(item, bytes):
                bytes_data = item

            if bytes_data is not None and isinstance(bytes_data, bytes):
                if bytes_data.startswith(b"RIFF") and b"WAVE" in bytes_data[0:12]:
                    return "audio"
                elif bytes_data.startswith(b"ID3"):
                    return "audio"
                elif any(
                    bytes_data.startswith(bytes([0xFF, header]))
                    for header in range(0xE0, 0xF0)
                ):
                    return "audio"
                elif bytes_data.startswith(b"OggS"):
                    return "audio"
                elif bytes_data.startswith(b"fLaC"):
                    return "audio"
                elif bytes_data.startswith(b"\xff\xf1") or bytes_data.startswith(
                    b"\xff\xf9"
                ):
                    return "audio"
                elif b"ftypM4A" in bytes_data[0:32] or b"ftypaac" in bytes_data[0:32]:
                    return "audio"
                return "image"

            elif isinstance(item, str):
                if item.startswith(("http://", "https://")):
                    url_path = urlparse(item).path.lower()
                    if any(
                        url_path.endswith(ext)
                        for ext in [
                            ".mp3",
                            ".wav",
                            ".ogg",
                            ".m4a",
                            ".aac",
                            ".flac",
                            ".wma",
                        ]
                    ):
                        return "audio"
                    elif any(
                        url_path.endswith(ext)
                        for ext in [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"]
                    ):
                        return "image"
                    return "text"
                elif item.startswith("data:"):
                    mime_type = item.split(";")[0].split(":")[1].lower()
                    if mime_type.startswith("audio/"):
                        return "audio"
                    elif mime_type.startswith("image/"):
                        return "image"
                    elif mime_type.startswith("application/pdf"):
                        return "pdf"
                    return "text"
                elif "." in item:
                    file_ext = os.path.splitext(item)[1].lower()
                    if file_ext in [
                        ".mp3",
                        ".wav",
                        ".ogg",
                        ".m4a",
                        ".aac",
                        ".flac",
                        ".wma",
                    ]:
                        return "audio"
                    elif file_ext in [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"]:
                        return "image"
                return "text"
            return "text"
        except MediaNotAccessibleError:
            raise
        except Exception as e:
            # If any error occurs during detection, default to text
            logger.error(f"Error detecting input type: {e}\n{traceback.format_exc()}")
            return "text"

    try:
        # If input_item is a dictionary, process each value
        if isinstance(input_item, dict):
            result = {}
            for key, value in input_item.items():
                # If the value is a nested dictionary, recursively process it
                if isinstance(value, dict):
                    result[key] = detect_input_type(value, tells_judge=tells_judge)
                elif isinstance(value, list):
                    # Handle list values (e.g., multiple images in a column)
                    result[key] = detect_input_type(value, tells_judge=tells_judge).get(
                        "type", "text"
                    )
                else:
                    result[key] = detect_single_item(value)
            return result
        # Handle list inputs (e.g., JSON array of image URLs)
        elif isinstance(input_item, list):
            if not input_item:
                return {"type": "text"}
            # Detect type of each item in the list
            detected_types = []
            for item in input_item:
                item_type = detect_single_item(item)
                detected_types.append(item_type)
            # If all items are images, return 'images' (plural) to indicate multi-image
            if all(t == "image" for t in detected_types):
                return {"type": "images"}
            if all(t is _LOST_FILE for t in detected_types):
                return {"type": _LOST_FILE}
            # If all items are the same type, return that type
            if len(set(detected_types)) == 1:
                kind = detected_types[0]
                if kind in ("text", "file"):
                    kind = _type_of_list(input_item, detected_types, str(kind))
                return {"type": kind}
            # Mixed types - default to text (caller should handle explicitly)
            logger.warning(
                "detect_input_type_mixed_list",
                detected_types=detected_types,
                message="List contains mixed types, defaulting to text",
            )
            return {"type": _type_of_list(input_item, detected_types, "text")}
        # Handle JSON array string (e.g., '["url1", "url2"]')
        elif isinstance(input_item, str):
            # Try to parse as JSON array
            try:
                parsed = json.loads(input_item)
                if isinstance(parsed, list) and len(parsed) > 0:
                    # Recursively detect type of the parsed list
                    return detect_input_type(parsed, tells_judge=tells_judge)
            except (json.JSONDecodeError, TypeError):
                pass
            # Not a JSON array, detect as single item
            return {"type": detect_single_item(input_item)}
        else:
            return {"type": detect_single_item(input_item)}
    except MediaNotAccessibleError:
        raise
    except Exception as e:
        return {"type": "text", "error": str(e)}
