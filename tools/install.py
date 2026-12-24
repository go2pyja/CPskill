"""Install an exact local copy. Preserve the previous skill on explicit upgrades."""

from __future__ import annotations

import argparse
import datetime
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.dont_write_bytecode = True
from sync import audit, existing, extras, sha


def main():
    p = argparse.ArgumentParser(description="在用户技能目录安装 studio-lab")
    p.add_argument("--skills-dir", type=Path, default=Path.home() / ".codex" / "skills")
    p.add_argument("--update", action="store_true", help="保存已有版本的备份后更新")
    p.add_argument("--setup", action="store_true", help="安装 Python 依赖并执行离线自检")
    a = p.parse_args()
    target = a.skills_dir.resolve() / "studio-lab"
    if target.is_symlink() or target.resolve().is_relative_to(ROOT) or ROOT.is_relative_to(target):
        raise SystemExit("安装位置与仓库重叠或是链接")
    if target.exists() and not a.update:
        raise SystemExit("已有同名技能。确认升级后使用 --update，旧目录将备份。")
    if target.exists() and (
        not (target / "SKILL.md").is_file()
        or "name: studio-lab" not in (target / "SKILL.md").read_text(encoding="utf8")
    ):
        raise SystemExit("拒绝替换未知目录")
    content = extras() | {"runtime/" + k: v for k, v in existing().items()}
    audit(content)
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=target.parent) as td:
        temp = Path(td) / "studio-lab"
        for key, raw in content.items():
            path = temp / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            if sha(path.read_bytes()) != sha(raw):
                raise SystemExit("安装文件校验失败")
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(temp / "scripts/doctor.py"), "--files-only"],
            check=True,
        )
        previous = None
        if target.exists():
            previous = (
                target.parent.parent
                / "studio-lab-backups"
                / datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            )
            previous.parent.mkdir(exist_ok=True, parents=True)
            if previous.parent.is_symlink() or previous.exists():
                raise SystemExit("备份目录异常")
            target.rename(previous)
            print("旧版已移至", previous)
        try:
            temp.rename(target)
        except OSError:
            if previous:
                previous.rename(target)
            raise
    print("安装完成", target)
    if a.setup:
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(target / "scripts/setup.py")], check=True
        )


if __name__ == "__main__":
    main()
