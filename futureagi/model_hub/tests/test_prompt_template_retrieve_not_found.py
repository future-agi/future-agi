import logging
import uuid

import pytest
from rest_framework import status as http_status


@pytest.mark.django_db
def test_prompt_template_retrieve_unknown_id_is_404_without_error_log(
    auth_client, caplog
):
    with caplog.at_level(logging.ERROR):
        response = auth_client.get(f"/model-hub/prompt-templates/{uuid.uuid4()}/")

    assert response.status_code == http_status.HTTP_404_NOT_FOUND
    assert not [
        record
        for record in caplog.records
        if "Error retrieving prompt template" in record.getMessage()
    ]
