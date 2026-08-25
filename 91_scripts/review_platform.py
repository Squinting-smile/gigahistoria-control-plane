"""Review-platform boundary used by workflow code.

Feishu/lark-cli is the bundled adapter. Business orchestration depends on this
protocol rather than constructing a platform client directly.
"""

from __future__ import annotations

from typing import Any, Protocol

from sync_feishu import LarkClient


class ReviewPlatformClient(Protocol):
    def run(self, args: list[str], **kwargs: Any) -> Any: ...
    def fields(self, base_token: str, table_id: str) -> Any: ...
    def record_list(self, base_token: str, table_id: str, **kwargs: Any) -> Any: ...
    def record_upsert(self, base_token: str, table_id: str, records: Any, **kwargs: Any) -> Any: ...
    def record_delete(self, base_token: str, table_id: str, record_ids: Any) -> Any: ...
    def batch_create(self, base_token: str, table_id: str, records: Any) -> Any: ...
    def batch_update(self, base_token: str, table_id: str, records: Any) -> Any: ...


def create_review_client(*, readonly_setup: bool = False) -> ReviewPlatformClient:
    return LarkClient(allow_disabled_readonly=readonly_setup)


__all__ = ["ReviewPlatformClient", "create_review_client"]
