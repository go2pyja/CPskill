"""Check an installed lab without credentials, external services or production source."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
RUNTIME = HOME / "runtime"


def require(value, message):
    if not value:
        raise RuntimeError(message)


def verify_files():
    info = json.loads((RUNTIME / "bundle.json").read_text("utf8"))
    require(info["schema"] == 1, "不支持此包的版本")
    files = {
        p.relative_to(RUNTIME).as_posix(): p
        for p in RUNTIME.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p != RUNTIME / "bundle.json"
    }
    require(files.keys() == info["files"].keys(), "包内运行文件缺少或有新增，请重新安装后核对")
    for name, p in files.items():
        require(not p.is_symlink() and p.resolve().is_relative_to(RUNTIME), "不接受外部文件链接")
        require(hashlib.sha256(p.read_bytes()).hexdigest() == info["files"][name], "文件版本不符 " + name)
    return info


def offline_guard(event, args):
    if event == "socket.connect":
        addr = args[1]
        if not isinstance(addr, tuple) or addr[0] not in ("127.0.0.1", "::1"):
            raise RuntimeError("自检禁止联网")
    if event == "socket.getaddrinfo" and args[0] not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("自检禁止域名查询")


def main():
    p = argparse.ArgumentParser(description="离线检查 Studio Lab 的完整性和依赖")
    p.add_argument("--files-only", action="store_true")
    p.add_argument("--out", type=Path, help="可选。保留示例报告，需要使用新目录")
    a = p.parse_args()
    sys.dont_write_bytecode = True
    info = verify_files()
    print("Git", info["commit"], "| 文件校验", len(info["files"]))
    if a.files_only:
        return
    sys.addaudithook(offline_guard)
    sys.path[:0] = [str(HOME / "scripts"), str(RUNTIME / "src")]
    import engine
    import lab
    import burn_receipt
    from chain_parallelism.skill_runtime.registry import reference_content

    for module in (
        "infrastructure.db",
        "infrastructure.s3",
        "api_services.asr",
        "api_services.video_callbacks",
        "creative.frame_audit",
        "creative.episode_v2_media",
        "subtitles.nodes",
        "video_concat.client",
        "lab_entry",
    ):
        importlib.import_module("chain_parallelism." + module)
    for name in ("psycopg", "boto3", "sqlalchemy", "PIL"):
        importlib.import_module(name)
    require(info["contract"] == engine.contract_digest(), "合同摘要错误")
    require(callable(burn_receipt.build_client), "字幕交付适配器不可用")
    if not shutil.which("ffprobe"):
        print("提示：仅当字幕烧录回执缺少时长时，需要 FFmpeg 的 ffprobe 核验成片。")
    refs = engine.snapshot()
    for r in refs.values():
        reference_content(r)
    print("生产合同", info["contract"], "| 可读引用", len(refs))
    import asyncio
    from types import SimpleNamespace

    async def check_structured_step():
        recorder = engine.Recorder("studio-lab-check", None, 0, True)
        async with recorder.step("assess_opening", stage="creative") as step:
            step.set_schema_chars(42)
            require(step.record.schema_chars == 42, "首帧审查和字幕校对的结构化记录器不可用")

    asyncio.run(check_structured_step())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        target = a.out.resolve() if a.out else tmp / "output"
        sample = HOME / "examples/brief.txt"
        # The smoke test is the same public plan path, without a user's private settings.
        empty = tmp / "empty.env"
        empty.touch()
        args = SimpleNamespace(
            mode="plan",
            repo=RUNTIME,
            sample=None,
            brief=sample,
            start=1,
            end=1,
            env_file=empty,
            out=target,
            groups=None,
            title="Studio Lab · 离线自检",
            expect_contract=info["contract"],
            max_calls=1,
            images=0,
            videos=0,
            delivery=False,
            offline_report=True,
        )
        if a.out:
            require(not target.is_relative_to(HOME), "报告必须放到 Skill 外")
        require(asyncio.run(lab.main(args)) == 0, "示例预览失败")
        result = json.loads((target / "report.json").read_text("utf8"))
        stages = result["groups"][0]["stages"]
        require([s["status"] for s in stages] == ["planned"] + ["skipped"] * 5, "阶段隔离错误")
        require(len(stages[0]["calls"]) == 1 and stages[0]["calls"][0]["messages"], "首轮消息为空")
        require((target / "index.html").stat().st_size > 2000, "报告异常")
    mods = [
        m for k, m in sys.modules.items() if k == "chain_parallelism" or k.startswith("chain_parallelism.")
    ]
    require(
        all(Path(m.__file__).resolve().is_relative_to(RUNTIME) for m in mods if getattr(m, "__file__", None)),
        "加载了包外的生产模块",
    )
    print(f"自检通过。包内加载 {len(mods)} 个业务模块，未提交模型、图片或视频请求。")


if __name__ == "__main__":
    try:
        main()
    except ImportError as exc:
        print("依赖未就绪，请先使用 scripts/setup.py 安装依赖。缺少模块", exc.name, file=sys.stderr)
        sys.exit(1)
