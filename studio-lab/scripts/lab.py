"""Stage selection, experimental groups and public reports. Never resumes a Studio task."""

import argparse
import asyncio
import os
import sys
import uuid
from copy import deepcopy
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOME / "scripts"))
sys.dont_write_bytecode = True

from report import render
from view import (
    Files,
    card,
    clean,
    inputs,
    load,
    new_stage,
    outputs,
    patch,
    read,
    reference_sets,
    save,
    walk,
)

sys.dont_write_bytecode = True
for k in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2"):
    os.environ[k] = "false"


def parse():
    p = argparse.ArgumentParser(description="Studio Lab · 单集阶段实验")
    p.add_argument("mode", choices=["replay", "plan", "run"])
    p.add_argument("--repo", type=Path, default=HOME / "runtime", help=argparse.SUPPRESS)
    p.add_argument("--env-file", type=Path)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--sample", type=Path)
    g.add_argument("--brief", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--title")
    p.add_argument("--groups", type=Path)
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--end", type=int, default=6)
    p.add_argument("--max-calls", type=int, default=80)
    p.add_argument("--images", type=int, default=0)
    p.add_argument("--videos", type=int, default=0)
    p.add_argument("--delivery", action="store_true")
    p.add_argument("--expect-contract")
    p.add_argument("--offline-report", action="store_true", help="仅生成文字报告，不嵌入媒体")
    a = p.parse_args()
    if not 1 <= a.start <= a.end <= 6:
        p.error("需要 1 <= start <= end <= 6")
    if a.mode != "run" and (a.images or a.videos or a.delivery):
        p.error("仅 run 模式接受生成额度")
    if a.mode == "replay" and (a.brief or a.groups or a.expect_contract):
        p.error("回放只能读取原始快照")
    if a.brief and a.start != 1:
        p.error("只有文字时请从剧本阶段开始")
    if a.env_file and not a.env_file.is_file():
        p.error("指定的本地配置不存在")
    if min(a.images, a.videos) < 0 or a.max_calls < 1:
        p.error("额度不能为负，调用上限须为正数")
    if a.delivery and not a.videos:
        p.error("仅可交付本次实验的视频")
    if a.videos and a.end != 6:
        p.error("未包含第 6 阶段")
    if a.images and not {2, 4, 5}.intersection(range(a.start, a.end + 1)):
        p.error("区间不含图片生成阶段")
    if a.mode == "run" and a.start == 6 and not a.videos:
        p.error("只查看视频请求请使用 plan")
    a.out = a.out.resolve()
    if a.out.exists():
        p.error("输出目录已存在，请使用新的实验目录")
    if a.sample:
        a.sample = a.sample.resolve()
    if a.repo:
        a.repo = a.repo.resolve()
        if a.out.is_relative_to(a.repo):
            p.error("实验目录请放在生产项目外")
    return a


def groups(a, source):
    rows = load(a.groups) if a.groups else [{"name": "原始记录" if a.mode == "replay" else "A · 基准"}]
    if not isinstance(rows, list) or not rows:
        raise ValueError("分组必须是非空数组")
    names = set()
    for r in rows:
        if not isinstance(r, dict) or set(r) - {"name", "skills", "draft", "from_group", "manager"}:
            raise ValueError("未知分组配置")
        if not r.get("name") or not isinstance(r["name"], str) or r["name"] in names:
            raise ValueError("组名不能为空或重复")
        names.add(r["name"])
        if set(r.get("manager", {})) - {
            "model",
            "reasoning_effort",
            "temperature",
            "top_p",
            "max_completion_tokens",
            "protocol",
            "responses_provider",
        }:
            raise ValueError("不允许该参数，请使用项目现有模型配置")
        if a.start == 6 and (r.get("skills") or r.get("manager")):
            raise ValueError("第6阶段直接使用视频提示词，不会重新写词")
        if "draft" in r:
            d = load(a.groups.parent / r["draft"])
            if d.get("source") != source:
                raise ValueError("草稿来源和快照不符")
            orig = {x["group"] for x in d["changes"]}
            if len(orig) > 1 and not r.get("from_group"):
                raise ValueError("多组草稿需选择 from_group")
            r["changes"] = [c for c in d["changes"] if c["group"] == r.get("from_group", c["group"])]
            if not r["changes"]:
                raise ValueError("未选到任何修改")
        r["skills"] = {k: (a.groups.parent / v).resolve() for k, v in r.get("skills", {}).items()}
    return rows


def historic(s, i, files, archive):
    out = outputs(s, i, files)
    if i == 6:
        latest = {}
        for row in archive:
            if row["kind"] in ("video", "final_video"):
                key = row["resource_key"]
                if key not in latest or row["version"] >= latest[key]["version"]:
                    latest[key] = row
        if latest:
            pairs = s["artifacts"].get("prompt_pairs") or {}
            segments = {
                x["segment_id"]: x for x in (s["artifacts"].get("video_groups") or {}).get("groups", [])
            }
            out = [
                card(
                    ("交付成片" if r["kind"] == "final_video" else "分段视频")
                    + " · "
                    + k
                    + " · v"
                    + str(r["version"]),
                    pairs.get(k, {}).get("video_prompt", "归档版本 " + str(r["version"])),
                    key=k,
                    detail={"快照中的同段参数": segments[k], "视频参考": pairs[k].get("video_references")}
                    if k in pairs and k in segments
                    else None,
                    edit=f"artifacts.prompt_pairs.{k}.video_prompt" if k in pairs else None,
                    path=files.by_uri.get(r["storage_uri"]),
                )
                for k, r in latest.items()
            ]
    return out


def history_stats(manifest):
    rows = manifest.get("calls") or []

    def total(k):
        return sum(v[k] for v in rows if isinstance(v.get(k), int))

    if not rows:
        return ""
    return f"历史任务全程计量（含区间外）共 {len(rows)} 条记录，已知输入 {total('input_tokens'):,}、输出 {total('output_tokens'):,} Token。未按阶段猜分。"


def publish(data, a):
    # Scrub everything except file references produced by Files, which are consumed only by render.
    def items(doc):
        for group in doc["groups"]:
            for stage in group["stages"]:
                yield from stage["inputs"]
                yield from stage["outputs"]
                for refs in stage.get("ref_sets", []):
                    yield from refs["images"]

    paths = [x.get("path") for x in items(data)]
    public = clean(data)
    for r in walk(public):
        r.pop("path", None)
    save(a.out / "report.json", public)
    if not a.offline_report:
        for x, path in zip(items(public), paths, strict=True):
            if path:
                x["path"] = path
    render(public, a.out / "index.html")


def normalize(s):
    if s["request"]["production"].get("review_workflow") != "episode_v2":
        raise ValueError("该任务不是 episode_v2")
    # No CDN access or indirect external fetch in an offline preview.
    for r in walk([s["artifacts"], s["request"].get("reference_images")]):
        if any(
            str(r.get(k) or "").lower().startswith(("https:", "http:", "file:")) for k in ("s3_url", "s3_uri")
        ):
            raise ValueError("存在外部图片地址，请先使用已授权的 S3 原始快照")


async def main(a):
    manifest = {}
    archive = []
    settings = None
    eng = None
    if a.mode != "replay":
        if not (a.repo / "src/chain_parallelism/creative/episode_v2_workflow.py").exists():
            raise ValueError("生产源码目录不正确")
        sys.path.insert(1, str(a.repo / "src"))
        import engine as eng

        if not Path(eng.flow.__file__).resolve().is_relative_to(a.repo):
            raise ValueError("实际导入的项目路径不一致")
        settings = eng.Settings(
            _env_file=getattr(a, "env_file", None) or Path.home() / ".config" / "studio-lab" / ".env"
        )
        contract = eng.contract_digest()
        lock = load(a.repo / "bundle.json")
        if contract != lock["contract"]:
            raise ValueError("包内流程源码与版本清单不匹配，请重新安装对应版本")
        if a.expect_contract and contract != a.expect_contract:
            raise ValueError("项目摘要与指定版本不符")
        base = eng.snapshot()
    if a.sample:
        s = load(a.sample / "state.json")
        if (a.sample / "manifest.json").is_file():
            manifest = load(a.sample / "manifest.json")
        if (a.sample / "media.json").is_file():
            archive = load(a.sample / "media.json")
    else:
        s = await eng.brief(read(a.brief), settings)
    source = manifest.get("source") or s["request"]["task_id"]
    if eng:
        normalize(s)
    s.setdefault("artifacts", {})
    files = Files(a.sample, s)
    group_rows = groups(a, source)
    notes = list(manifest.get("caveats") or [])
    if eng:
        notes += ["按本地生产源码执行。关闭外部搜索，人工审阅在测试内按通过处理，遇到返工或澄清暂停。"]
        old = s.get("creative_references", {})
        if old:
            changed_refs = [k for k in base if k in old and base[k]["version"] != old[k].get("version")]
            if changed_refs:
                notes.append(f"本地与快照有 {len(changed_refs)} 个同名资料的版本不同，详见节点数据。")
            if eng.rounded_schedule(s) != eng.rounded_schedule(
                {"creative_references": base, "request": s["request"]}
            ):
                notes.append(
                    "历史时长规则与本地不同。重新写词走本地规则，直接测试第 6 阶段沿用原已审批提示词的规则。"
                )
        else:
            changed_refs = []
        if a.mode == "plan":
            notes += ["各节点独立使用快照预览首轮输入。没有实际调用，后续节点没有消费上一个预览的输出。"]
        if a.mode == "run":
            notes.append(
                f"本批共享提交上限为图片 {a.images}、视频 {a.videos}。每组至多 {a.max_calls} 次模型调用。"
            )
    else:
        notes += [
            "历史产物回放。分段视频旁展示快照中的同段提示词，历史版本是否一致需查原请求。本次没有新调用。"
        ]
        if stats := history_stats(manifest):
            notes.append(stats)
    data = dict(
        title=a.title or (s["artifacts"].get("story_spec") or {}).get("title") or "单集分阶段测试",
        source=source,
        version=("Git " + lock["commit"][:9] + " · " + contract[:12]) if eng else "历史快照",
        start=a.start,
        end=a.end,
        notes=notes,
        mode={"plan": "请求预览", "run": "隔离实测", "replay": "历史回放"}[a.mode],
        groups=[],
    )
    prepared = []
    for r in group_rows:
        src = deepcopy(s)
        changed = patch(src, r.get("changes", []), a.start, files)
        if r.get("manager"):
            src["request"]["production"].setdefault("manager", {}).update(r["manager"])
        refs = eng.inject(base, r["skills"]) if eng else {}
        if eng:
            eng.ProductionOptions.model_validate(src["request"]["production"])
            if changed and a.start == 6:
                eng.revise_video(s, src, refs, changed)
            if a.mode == "run":
                eng.initial(src, a.start, refs, "studio-lab-" + uuid.uuid4().hex)
        prepared.append((r, src, refs, changed))
    a.out.mkdir(parents=True, exist_ok=False)
    failed = False
    for number, (r, src, refs, changed) in enumerate(prepared, 1):
        stages = [new_stage(i) for i in range(1, 7)]
        data["groups"].append(dict(name=r["name"], stages=stages))
        trial = a.out / f"group-{number:02}"
        trial.mkdir()
        for st in stages[: a.end]:
            i = st["id"]
            if i < a.start or not eng:
                out = historic(src, i, files, archive)
                st.update(
                    status=("reused" if i < a.start else "ok") if out else "skipped",
                    inputs=inputs(src, i, files),
                    outputs=out,
                    ref_sets=reference_sets(src, i, files, archive=archive),
                    note="复用冻结的上游输入" if i < a.start else "历史留存内容" if out else "无可用归档",
                )
            if eng and i >= a.start:
                st["raw"].update(
                    {
                        "源码合同摘要": contract,
                        "本地与快照同名版本差异": changed_refs,
                        "实验替换": {k: refs[k]["version"] for k in r["skills"]},
                        "人工修改": changed,
                        "参数覆盖": r.get("manager", {}),
                    }
                )
            if a.mode == "plan" and i >= a.start:
                st["inputs"] = inputs(src, i, files)
                try:
                    await eng.simulate(src, refs, settings, a, st, files, changed)
                except Exception as ex:
                    st.update(status="error", note=eng.describe(ex))
        if a.mode == "run":
            try:
                await eng.run(src, refs, settings, a, stages, trial, files, changed, source)
            except Exception as ex:
                st = next(
                    (t for t in stages[a.start - 1 :] if t["status"] in ("partial", "skipped")),
                    stages[a.start - 1],
                )
                st.update(status="error", note=eng.describe(ex))
            finally:
                await eng.close_shared_async_client()
        failed |= any(x["status"] in ("error", "partial") for x in stages)
        print(
            clean(r["name"]),
            [
                (t["id"], t["status"], t["note"][:120] if t["status"] in ("error", "partial") else "")
                for t in stages[a.start - 1 : a.end]
            ],
            flush=True,
        )
        if a.mode == "run":
            publish(data, a)
    if a.mode != "run":
        publish(data, a)
    print(a.out / "index.html")
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(parse())))
    except Exception as e:
        print(
            type(e).__name__,
            clean(str(e))[:320]
            if isinstance(e, (ValueError, KeyError, FileNotFoundError, ImportError))
            else "执行中止，请检查本地权限、依赖与实验参数。",
            file=sys.stderr,
        )
        sys.exit(1)
