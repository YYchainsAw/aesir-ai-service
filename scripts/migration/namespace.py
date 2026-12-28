"""Move legacy NPC directories into a game namespace without overwriting saves."""
import shutil
from pathlib import Path


def move_to_namespace(root: Path, game_id: str) -> int:
    target_root = root / game_id
    target_root.mkdir(parents=True, exist_ok=True)

    moved = 0
    for path in sorted(root.iterdir()):
        if not path.is_dir():
            continue
        if path.name == game_id:
            # 已经是命名空间目录
            continue
        target = target_root / path.name
        if target.exists():
            print(f"跳过：目标目录已存在 {target}")
            continue
        shutil.move(str(path), str(target))
        print(f"已迁移：{path} -> {target}")
        moved += 1

    return moved
