#!/usr/bin/env python3
"""迁移记忆目录：从旧的 ``data/memory/<npc_id>`` 到 ``data/memory/<game_id>/<npc_id>``。

B-01 路径改造后，旧数据不会自动出现在新路径下。本脚本在仓库根目录运行，
把 ``data/memory`` 下直接以 npc_id 命名的子目录移动到 ``data/memory/aesir/``
命名空间下；已在新路径下的目录跳过，避免重复迁移。

用法（项目根目录）：
    .venv/Scripts/python.exe scripts/migrate_memory_to_game_namespace.py
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__:
    from .migration.namespace import move_to_namespace
else:
    from migration.namespace import move_to_namespace


def migrate(*, memory_root: Path | None = None, game_id: str = "aesir") -> int:
    """执行迁移，返回迁移的目录数。"""
    root = memory_root or Path(__file__).resolve().parents[1] / "data" / "memory"
    if not root.exists():
        print(f"记忆根目录不存在：{root}")
        return 0

    return move_to_namespace(root, game_id)


if __name__ == "__main__":
    count = migrate()
    print(f"共迁移 {count} 个角色目录到 game_id='aesir' 命名空间下。")
    sys.exit(0)
