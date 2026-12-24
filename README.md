# CPskill · Studio Lab

让团队在 Codex 中选取单集任意连续阶段、对比多份写词规则和人工稿，并把请求、产物、回执与用量整理到离线 HTML 里。

团队只需本仓库和 Python。执行器使用随包的生产代码。只做预览和回放时无需网关、AWS 或数据库凭据。模型、图片、视频和在线导入需要各自的授权。

测试带字幕的交付时建议安装 FFmpeg 并将 `ffprobe` 加入 PATH。仅当云端烧录成功且缺少必需的时长字段时，独立版会核验文件摘要并调用它实测时长。正常回执、无字幕任务和离线预览不依赖它。

## 交给 Codex 安装

把这一段发给 Codex 即可。

> 从 https://github.com/go2pyja/CPskill.git 克隆项目，阅读 README.md。使用 Python 3.12 执行 tools/install.py --setup，把 studio-lab 安装到我的个人技能目录。先用自带的咖啡厅小故事离线预览第一阶段，给我 HTML 链接，不调用模型。

手动安装可在仓库外执行下面的命令。优先 Python 3.12，最低 3.11。

```sh
git clone https://github.com/go2pyja/CPskill.git
cd CPskill
python -I -B -X utf8 tools/install.py --setup
```

- 默认安装在 `~/.codex/skills/studio-lab`，依赖放在 `~/.cache/studio-lab`。再次安装使用 `git pull --ff-only` 和 `python -I -B -X utf8 tools/install.py --update --setup`，上一个技能目录会移动到同一技能根目录上一级的 `studio-lab-backups/`。
- 也可把安装 ZIP 里唯一的 `studio-lab` 目录解压到个人技能目录，再运行其 `scripts/setup.py`。这个目录包含运行时、写词资料、依赖清单与报告模板。第三方 Python 包在首次安装时下载，支持本地 wheel 目录。
- 在新会话调用 `$studio-lab`。配置样例见 [env.example](studio-lab/env.example)，只在用户目录 `~/.config/studio-lab/.env` 填入有权使用的配置。真实任务的快照、草稿、配置文件和报告应保存在仓库之外。

## 团队可以怎么测

> 用 $studio-lab 从导演分镜测到资产。冻结上游，A 保持原版，B 只换场景写词 Skill。先给我两组的请求预览。

> 用 $studio-lab 复用这份已审首帧快照，B 用我导出的第 3 段视频改稿。两个版本的参考图顺序和秒数必须一致。只组装请求，不提交。

| 阶段 | 使用的上游 | 可以观察的输出 |
| --- | --- | --- |
| 1 剧本 | 需求、已提供的角色资料 | 分场、动作、对白、情绪曲线 |
| 2 地点平面图 | 剧本 | 估时、布局提示词、平面图 |
| 3 导演分镜 | 已审平面图、剧本和估时 | 镜头、动作、摄影及衔接 |
| 4 资产 | 已审分镜及上游 | 人物、场景、物品及对应图片 |
| 5 首帧与提示词 | 分镜、布局和已选资产 | 摄影分段、成对提示词、首帧与审核结果 |
| 6 视频与交付 | 已批准首帧和同版参考图 | VP 参数、各段视频、合成和字幕 |

`replay` 看历史归档。`plan` 按同一快照独立预览各阶段的首轮请求。`run` 才会实际推进并传递新产物。实验内使用生产审批转换，审批通过只影响当前实验。遇到需要澄清、返工、缺少上游或未授权媒体时会暂停。详见 [使用指南](studio-lab/references/run.md)、[快照导入](studio-lab/references/import.md) 和 [媒体权限与额度](studio-lab/references/media.md)。

## 维护者怎样同步

团队成员无需做这一步。维护者使用本机可信的生产 Git 仓库和已安装本包依赖的 Python。解释器位置可运行 `python studio-lab/scripts/setup.py --python-path` 获取。下方 `python` 表示该环境的解释器。`--source` 只读，`--ref` 接受提交、标签或分支。工具不会拉取生产工作树内未提交的改动。

```sh
# 仅检查差异。0 表示一致，2 表示候选通过且有待同步变更
python -I -B tools/sync.py --source <path-to-production> --ref HEAD

# 更新本仓库中的生成目录，构建团队 ZIP，不推送
python -I -B tools/sync.py --source <path-to-production> --ref <commit> --apply --zip dist/studio-lab.zip
python -I -B -m unittest discover -s tests -p "*.py"
git diff --stat
git diff -- studio-lab/runtime
```

查看实际差异，确认新增代码、上游资料的发布权限并排除任何私有数据，再提交并推送。已获发布授权且核对过同一候选提交时，也可从干净且与远端同步的 CPskill 主分支执行下面的一条命令。它只会提交生成目录，使用普通推送，远端发生分叉时停止。没有后台轮询或生产项目钩子。

```sh
python -I -B tools/sync.py --source <path-to-production> --ref <reviewed-commit> --apply --publish --zip dist/studio-lab.zip
```

只重新打包已签入的版本时执行 `python -I -B tools/sync.py --zip dist/studio-lab.zip`。每次运行都从白名单取文件，检查常见敏感内容、包内文件摘要、工作流摘要、注册资源和文本预览。自动检测不能取代公开前的人工检查。生产依赖变更时更新 `tools/deps.py` 和 3.12 约束文件，并在新虚拟环境重测。运行环境的具体版本见 [bundle.json](studio-lab/runtime/bundle.json)。

## 实现边界

- [extract.py](tools/extract.py) 从 Git 归档出发，按 Python 导入和生产摘要涉及的目录提取代码。新建请求只抽取 Studio 所用的数据模型和转换函数。没有启动生产控制台、任务服务或部署服务。写词资料保留完整注册清单，确保按需检索与生产版本一致。
- [engine.py](studio-lab/scripts/engine.py) 负责隔离实验状态、传递上游、执行生产入口和记录调用。局部实验重建起点，不接管原任务。随包副本移除了生产存储桶、专用媒体主机地址和单一旧任务的历史交付特例。使用真实服务前要独立配置。
- 上游目录基于 [infinite-creation](https://github.com/SwotAtmk/infinite-creation) 的写词资料及本地适配，保留其 [MIT 声明](studio-lab/runtime/src/chain_parallelism/skills/LICENSE.md) 和来源清单。内部资料供运行器读取，团队测试替换通过 `scripts/catalog.py` 导出实际生效的版本，在仓库外编辑。
- 生产代码版本和已部署服务可能不同。对照时核对 Git 提交、工作流摘要、模型与参数。项目数据库、实时回调、费用和队列时长需要另做授权联测。
