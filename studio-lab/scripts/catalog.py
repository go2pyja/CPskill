"""Read the effective production registry. Export exactly one authorized editable copy."""

import argparse
import json
import sys
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description="查看本地实际生效的 Skill，或导出一份实验副本")
    p.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1] / "runtime", help=argparse.SUPPRESS
    )
    p.add_argument("--id")
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    if bool(a.id) != bool(a.out):
        p.error("导出需要 --id 和 --out")
    root = a.repo.resolve()
    sys.dont_write_bytecode = True
    sys.path.insert(1, str(root / "src"))
    from chain_parallelism.creative.episode_v2_roles import ROLE_SKILLS, role_skill_ids
    from chain_parallelism.skill_runtime import registry
    from chain_parallelism.workflow import contract_digest

    if not Path(registry.__file__).resolve().is_relative_to(root):
        p.error("生产源码路径不一致")
    refs = registry.snapshot_references("creative.manager", episode=True, layout_episode=True)
    roles = {k: role_skill_ids(k, refs) for k in ROLE_SKILLS}
    if a.id:
        if a.id not in refs or refs[a.id].get("kind") != "skill":
            p.error("未找到生效的 Skill")
        if a.out.resolve().is_relative_to(root) or a.out.exists():
            p.error("请选择项目外的新文件")
        a.out.parent.mkdir(parents=True, exist_ok=True)
        with a.out.open("x", encoding="utf8", newline="\n") as f:
            f.write(registry.reference_content(refs[a.id]))
    print(
        json.dumps(
            dict(
                contract=contract_digest(),
                roles=roles,
                skills={
                    k: {t: v.get(t) for t in ("version", "source_file", "chars")}
                    for k, v in refs.items()
                    if v.get("kind") == "skill" and (not a.id or k == a.id)
                },
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
