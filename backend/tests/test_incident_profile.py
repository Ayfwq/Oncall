from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from oncall.application.incident_memory import (
    _canonical_library_key,
    _valid_profile_extension,
    merge_profile,
    read_profile,
)


def test_late_review_cannot_restore_a_replaced_profile_preference(monkeypatch, tmp_path):
    user_id = uuid4()
    monkeypatch.setattr(
        "oncall.application.incident_memory._profile_path",
        lambda owner: tmp_path / f"{owner}.json",
    )
    now = datetime.now(UTC)
    old = SimpleNamespace(created_at=now - timedelta(days=1), content="以后报告用英文")
    new = SimpleNamespace(created_at=now, content="取消报告语言偏好")
    originals = {"old": old, "new": new}
    earlier = {
        "key": "report_language",
        "value": "en",
        "source_message_id": "old",
        "quote": old.content,
    }
    reset = {
        "key": "report_language",
        "value": None,
        "source_message_id": "new",
        "quote": new.content,
    }

    merge_profile(user_id, [reset], originals)
    merge_profile(user_id, [earlier], originals)
    merge_profile(user_id, [reset], originals)

    profile = read_profile(user_id)
    assert profile["preferences"]["report_language"]["value"] is None
    assert profile["preferences"]["report_language"]["source_message_id"] == "new"
    assert profile["revision"] == 1


def test_library_extension_is_dynamic_but_catalogued_and_ordered(monkeypatch, tmp_path):
    user_id = uuid4()
    monkeypatch.setattr(
        "oncall.application.incident_memory._profile_path",
        lambda owner: tmp_path / f"{owner}.json",
    )
    old = SimpleNamespace(
        created_at=datetime.now(UTC) - timedelta(days=1), content="以后使用 psycopg2"
    )
    new = SimpleNamespace(created_at=datetime.now(UTC), content="以后避免使用 psycopg2")

    merge_profile(
        user_id,
        [
            {
                "key": "library.psycopg2",
                "value": True,
                "source_message_id": "old",
                "quote": old.content,
            }
        ],
        {"old": old},
    )
    merge_profile(
        user_id,
        [
            {
                "key": "library.psycopg",
                "value": False,
                "source_message_id": "new",
                "quote": new.content,
            },
            {
                "key": "library.unknown_package",
                "value": True,
                "source_message_id": "new",
                "quote": new.content,
            },
        ],
        {"new": new},
    )

    profile = read_profile(user_id)
    assert _canonical_library_key("library.psycopg2") == "library.psycopg"
    assert _valid_profile_extension("library.httpx", True)
    assert not _valid_profile_extension("library.arbitrary", True)
    assert profile["extensions"]["library.psycopg"]["value"] is False
    assert profile["extensions"]["library.psycopg"]["source_message_id"] == "new"
    assert "library.unknown_package" not in profile["extensions"]
