# 读取 Studio 任务

手头已有可信的本地样本时直接复用。只有要读取新的已授权线上任务时才需要数据库连接。导入不调用模型，不改动原任务。不要把密钥、连接串或签名地址写到命令或报告中。

用本 Skill 独立虚拟环境的 Python 执行，以下参数由 Codex 代填。命令中的 `<skill>` 指本 Skill 文件夹。

```text
python -B <skill>/scripts/snapshot.py --session <Studio会话ID> --out <新的私有样本目录> --compact --download
```

- 也可使用 `--task <任务ID>`。同一会话有多个任务时同时提供两个 ID。只查给定任务，不按标题遍历。配置 `STUDIO_LAB_ACTOR` 或传入 `--actor` 可额外限定任务账号，不能替代数据库权限。
- 默认读取 `~/.config/studio-lab/.env`、进程环境中的 PostgreSQL 连接和 AWS 配置。可指定 `--env-file`、`--profile`。只有操作方明确使用其获授权运行时配置时，才传 `--runtime-id` 和 `--region`。线上使用只读账号或已获授权的服务身份。数据库查询在可重复读的只读事务内完成。
- `--download` 读取同桶、同账号、同任务登记的 S3 图片及视频，每个地址只取一次。默认不取原始上传件；确实需要用户提供的人物参考图且有权使用时追加 `--include-uploads`。不带 `--download` 只导出快照和媒体索引。下载缺失应标明，不能自行重生图替代。
- `state.json` 是最后一次媒体执行前存档，不包含该次尚未产生的结果。剧本、分镜与上游资料在其 `artifacts` 和 `records` 下。分段视频、成片另见 `media.json`，`files.json` 将已下载的原始定位符映射到相对路径。`manifest.json` 记录任务来源、阶段、模型配置和历史计量。
- 去掉 `--compact` 可额外保留各已存在的媒体节点入口 `2.json`、`4.json`、`5.json`、`6.json` 及 `delivery.json`。它们是对应阶段写词后、执行媒体前的状态。不要把这些写词结果作为同阶段新一轮写词的输入。若用户后来回退改稿，不要拼接不同时点的版本。
- 仅支持有 `creative.production` 快照的单集 `episode_v2`。无此记录时使用本地样本。任务私有目录保留真实剧本、角色资料、历史规则和媒体定位符，勿随 Skill 分发。共享时仅使用获授权的已脱敏报告。
