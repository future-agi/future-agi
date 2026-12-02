from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, call

from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import (
    ListSearchAttributesRequest,
    ListSearchAttributesResponse,
)
from temporalio.service import RPCError, RPCStatusCode

from tfc.temporal.eval_tasks.registration import register_search_attributes
from tfc.temporal.eval_tasks.search_attributes import SEARCH_ATTRIBUTE_NAMES

KEYWORD = IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD
TEXT = IndexedValueType.INDEXED_VALUE_TYPE_TEXT


class TestRegistration(IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = AsyncMock()
        self.client = SimpleNamespace(operator_service=self.service)

    def listings(self, *attributes):
        self.service.list_search_attributes.side_effect = [
            ListSearchAttributesResponse(custom_attributes=attrs)
            for attrs in attributes
        ]

    async def test_refuses_existing_text_before_adding_missing_attributes(self):
        name = SEARCH_ATTRIBUTE_NAMES[0]
        self.listings({name: TEXT})
        with self.assertRaisesRegex(RuntimeError, rf"{name}.*Text.*Keyword"):
            await register_search_attributes(self.client, "default")
        self.service.add_search_attributes.assert_not_awaited()

    async def test_partial_already_exists_race_is_not_success(self):
        self.listings({}, {SEARCH_ATTRIBUTE_NAMES[0]: KEYWORD})
        self.service.add_search_attributes.side_effect = RPCError(
            "already exists", RPCStatusCode.ALREADY_EXISTS, b""
        )
        with self.assertRaisesRegex(RuntimeError, SEARCH_ATTRIBUTE_NAMES[1]):
            await register_search_attributes(self.client, "default")
        self.service.add_search_attributes.assert_awaited_once()

    async def test_verifies_add_then_leaves_all_keyword_attributes_untouched(self):
        complete = dict.fromkeys(SEARCH_ATTRIBUTE_NAMES, KEYWORD)
        self.listings({}, complete, complete)
        self.assertTrue(await register_search_attributes(self.client, "default"))
        self.assertFalse(await register_search_attributes(self.client, "default"))
        self.service.add_search_attributes.assert_awaited_once()
        self.assertEqual(
            self.service.list_search_attributes.await_args_list,
            [call(ListSearchAttributesRequest(namespace="default"))] * 3,
        )

    async def test_checks_types_again_after_add(self):
        complete = dict.fromkeys(SEARCH_ATTRIBUTE_NAMES, KEYWORD)
        name = SEARCH_ATTRIBUTE_NAMES[-1]
        self.listings({}, {**complete, name: TEXT})
        with self.assertRaisesRegex(RuntimeError, rf"{name}.*Text.*Keyword"):
            await register_search_attributes(self.client, "default")
