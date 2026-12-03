"""Minimal tests for storage normalization helpers."""

from uuid import UUID, uuid4
from typing import cast

import pytest

from bindu.common.protocol.types import Message
from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS, ReferenceLimitError
from bindu.server.storage.helpers.normalization import (
    check_reference_count,
    limit_reference_task_ids,
    normalize_uuid,
    normalize_message_uuids,
)


class TestNormalization:
    """Test normalization helper functions."""

    def test_normalize_uuid_with_uuid(self):
        """Test normalizing UUID object."""
        test_uuid = uuid4()

        result = normalize_uuid(test_uuid, "test_param")

        assert result == test_uuid
        assert isinstance(result, UUID)

    def test_normalize_uuid_with_string(self):
        """Test normalizing UUID string."""
        uuid_str = "550e8400-e29b-41d4-a716-446655440000"

        result = normalize_uuid(uuid_str, "test_param")

        assert isinstance(result, UUID)
        assert str(result) == uuid_str

    def test_normalize_message_uuids_with_task_id(self):
        """Test normalizing message with task_id override."""
        task_id = uuid4()
        message = cast(Message, {"role": "user", "content": "test"})

        result = normalize_message_uuids(message, task_id=task_id)

        assert result["task_id"] == task_id

    def test_normalize_message_uuids_with_context_id(self):
        """Test normalizing message with context_id override."""
        context_id = uuid4()
        message = cast(Message, {"role": "user", "content": "test"})

        result = normalize_message_uuids(message, context_id=context_id)

        assert result["context_id"] == context_id

    def test_normalize_message_uuids_converts_string_ids(self):
        """Test normalizing message converts string UUIDs."""
        task_id_str = "550e8400-e29b-41d4-a716-446655440000"
        context_id_str = "660e8400-e29b-41d4-a716-446655440000"
        message_id_str = "770e8400-e29b-41d4-a716-446655440000"

        message = cast(
            Message,
            {
                "role": "user",
                "task_id": task_id_str,
                "context_id": context_id_str,
                "message_id": message_id_str,
                "content": "test",
            },
        )

        result = normalize_message_uuids(message)

        assert isinstance(result["task_id"], UUID)
        assert isinstance(result["context_id"], UUID)
        assert isinstance(result["message_id"], UUID)

    def test_normalize_message_uuids_handles_reference_task_ids(self):
        """Test normalizing message with reference_task_ids."""
        ref_id1 = "550e8400-e29b-41d4-a716-446655440000"
        ref_id2 = "660e8400-e29b-41d4-a716-446655440000"

        message = cast(
            Message,
            {
                "role": "user",
                "content": "test",
                "reference_task_ids": [ref_id1, ref_id2],
            },
        )

        result = normalize_message_uuids(message)

        assert len(result["reference_task_ids"]) == 2
        assert all(isinstance(rid, UUID) for rid in result["reference_task_ids"])


class TestLimitReferenceTaskIds:
    """limit_reference_task_ids caps the list and drops repeats in order."""

    @staticmethod
    def _msg(refs):
        return cast(Message, {"role": "user", "reference_task_ids": refs})

    def test_duplicates_removed_first_order_kept(self):
        a, b, c = uuid4(), uuid4(), uuid4()
        message = self._msg([b, a, b, c, a])

        result = limit_reference_task_ids(message)

        assert result is message
        assert result["reference_task_ids"] == [b, a, c]

    def test_exactly_at_limit_accepted(self):
        refs = [uuid4() for _ in range(MAX_REFERENCE_TASK_IDS)]

        result = limit_reference_task_ids(self._msg(list(refs)))

        assert result["reference_task_ids"] == refs

    def test_over_limit_refused_and_left_unchanged(self):
        refs = [uuid4() for _ in range(MAX_REFERENCE_TASK_IDS + 1)]
        message = self._msg(list(refs))

        with pytest.raises(ReferenceLimitError) as exc:
            limit_reference_task_ids(message)

        assert isinstance(exc.value, ValueError)
        assert str(MAX_REFERENCE_TASK_IDS) in str(exc.value)
        assert message["reference_task_ids"] == refs

    def test_limit_counts_before_deduplication(self):
        """65 copies of one id is over the limit even though one is unique."""
        same = uuid4()
        with pytest.raises(ReferenceLimitError):
            limit_reference_task_ids(self._msg([same] * (MAX_REFERENCE_TASK_IDS + 1)))

    def test_absent_or_empty_list_passes_through(self):
        no_key = cast(Message, {"role": "user"})
        assert limit_reference_task_ids(no_key) == {"role": "user"}

        empty = self._msg([])
        assert limit_reference_task_ids(empty)["reference_task_ids"] == []

        none = self._msg(None)
        assert limit_reference_task_ids(none)["reference_task_ids"] is None


class TestCheckReferenceCount:
    """check_reference_count looks only at the raw list length."""

    def test_over_limit_refused_without_parsing_entries(self):
        message = cast(
            Message,
            {"reference_task_ids": [object()] * (MAX_REFERENCE_TASK_IDS + 1)},
        )
        with pytest.raises(ReferenceLimitError):
            check_reference_count(message)

    def test_at_limit_or_absent_accepted_and_unchanged(self):
        refs = ["x"] * MAX_REFERENCE_TASK_IDS
        message = cast(Message, {"reference_task_ids": refs})
        check_reference_count(message)
        assert message["reference_task_ids"] is refs
        check_reference_count(cast(Message, {}))
        check_reference_count(cast(Message, {"reference_task_ids": None}))
