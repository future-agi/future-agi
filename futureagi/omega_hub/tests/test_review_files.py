"""A reviewer reads a submission's files whole (GET /v1/review/submissions/{id}/files/{path}).

A text file comes in full however long it is, and a picture comes as its own bytes with its own
type, so what a maintainer approves is what the page can show. The public file view keeps its limit:
there the archive is the whole file.
"""

import pytest

from omega_hub.tests.helpers import entry_files, run_checks, submit, token_client

pytestmark = pytest.mark.django_db

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 400
LAST_LINE = "export const theLastLine = 4200;"
LONG = "".join(f"export const line{n} = {n};\n" for n in range(4000)) + LAST_LINE + "\n"


@pytest.fixture
def long_submission(world):
    """A submission in review with a text file and a picture that are each over 64 KB."""
    files = entry_files(
        "first-agent",
        extra={
            "long.mjs": LONG.encode(),
            "docs/shot.png": PNG,
            "docs/drawing.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
            "source/helper.mjs": b"export const help = 1;\n",
        },
    )
    assert len(LONG) > 64 * 1024 and len(PNG) > 64 * 1024
    created = submit(
        token_client(world.token_a),
        "future-agi",
        files,
        name="first-agent",
        version="1.0.0",
    )
    assert created.status_code == 201, created.content
    _, _, result = run_checks(files)
    assert result["submission"] == "in_review", result
    return created.json()["id"]


def read(client, submission_id, path):
    return client.get(f"/omega-hub/v1/review/submissions/{submission_id}/files/{path}")


def test_a_long_text_file_is_served_to_its_last_line(world, long_submission):
    response = read(world.b, long_submission, "long.mjs")
    assert response.status_code == 200
    assert response["Content-Type"] == "text/plain; charset=utf-8"
    assert response.content.decode() == LONG
    assert response.content.decode().rstrip("\n").split("\n")[-1] == LAST_LINE


def test_every_listed_file_is_served_with_the_size_the_list_gives(
    world, long_submission
):
    page = world.b.get(f"/omega-hub/v1/review/submissions/{long_submission}").json()
    listed = {row["path"]: row["bytes"] for row in page["files"]}
    assert {"long.mjs", "docs/shot.png", "source/helper.mjs"} <= set(listed)
    served = {
        path: len(read(world.b, long_submission, path).content) for path in listed
    }
    assert served == listed


def test_a_picture_is_served_as_a_picture(world, long_submission):
    response = read(world.b, long_submission, "docs/shot.png")
    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == "default-src 'none'"
    assert response.content == PNG


def test_an_svg_stays_plain_text(world, long_submission):
    response = read(world.b, long_submission, "docs/drawing.svg")
    assert response["Content-Type"] == "text/plain; charset=utf-8"
    assert response["X-Content-Type-Options"] == "nosniff"


def test_the_files_stay_closed_to_the_publisher_and_the_signed_out(
    world, long_submission
):
    from rest_framework.test import APIClient

    assert read(world.c, long_submission, "long.mjs").status_code in (403, 404)
    assert read(APIClient(), long_submission, "long.mjs").status_code in (401, 403, 404)
