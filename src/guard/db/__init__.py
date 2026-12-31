"""資料層：SQLite 讀寫、快照與 Diff。"""

from guard.db import snapshot_diff, writer

__all__ = ["writer", "snapshot_diff"]