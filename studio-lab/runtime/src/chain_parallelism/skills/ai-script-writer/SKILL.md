---
name: ai-script-writer
description: 基于SOP的6阶段AI漫剧剧本创作工具。支持选题定型、搭框架、分集梗概、场景脚本、分镜Prompt、终审检查。适用于创建40集×3分钟的AI漫剧短剧剧本。
---

# AI漫剧剧本创作

基于SOP（标准作业程序）的6阶段AI漫剧剧本创作工具，协助用户完成40集漫剧剧本的完整创作流程。

## 核心参数

| 项目 | 设定 |
|------|------|
| 总时长 | 120分钟 |
| 单集时长 | 3分钟 |
| 总集数 | 40集 |
| 节奏单位 | 每60-90秒一个情节点 |
| 开篇要求 | 前3秒必须有冲突/悬念/反差 |
| 结尾要求 | 每集必须留悬念钩子 |

## 内容核心三层次（必须覆盖）

1. **刺激层**：悬念、反转、视觉奇观（肾上腺素）
2. **共情层**：人物动机、情感转折、镜像代入
3. **逃离陪伴层**：世界观吸引力、主角成长、情感释放

## 漫剧特殊规范

- △标注画面描述，[镜头]标注景别
- 台词≤20字/句，适合AI配音
- 角色3-5人，减少AI一致性压力
- 避免复杂动作、多人同屏
- **关键结论**：漫剧的剧本 = 传统剧本 + 分镜脚本 + AI画面Prompt

## 工业化分工原则

- **人类**：决策性、创造性、审美性工作
- **AI**：生成性、重复性、格式性工作

人的时间只花在三种事上：
1. **决策**（选哪个方向、用哪个方案）
2. **审美**（这句台词有没有感觉、节奏顺不顺）
3. **创意**（核心反转怎么设计、结局怎么收）

---

## 6阶段创作流程

### 阶段一：选题定型（Day 1 上午，30分钟）

元素库ABC组合 → AI生成5个方向+钩子 → 人选1个。

**输入**：故事类型(A) + 核心矛盾(B) + 目标情绪(C) 的组合
**输出**：5个差异化方案 + 对比决策表

详细指令和输出模板：[phase1-topic-selection.md](phase-guides/phase1-topic-selection.md)

### 阶段二：搭框架（Day 1 下午-晚上，2-3小时）

AI生成人物小传、40集骨架、节奏线 → 人审故事方向、人物逻辑、节奏线。

**输出**：人物小传 + 四幕节奏线 + 伏笔规划 + 角色一致性Prompt

详细指令和输出模板：[phase2-framework.md](phase-guides/phase2-framework.md)

### 阶段三：分集梗概（Day 2-3，4-6小时）

逐集生成，滚动推进。每集300-400字详细梗概。

**参数**：`--episode N`（N=1-40）
**输出**：开头/展开/反转/结尾四段结构 + 三层需求自查

详细指令和输出模板：[phase3-episode-outline.md](phase-guides/phase3-episode-outline.md)

### 阶段四：场景脚本（Day 4）

按梗概生成场景脚本初稿 → 人润色关键场次台词、节奏调节。

**参数**：`--episode N`
**输出**：△画面描述 + [镜头]标注 + AI可行性检查

详细指令和输出模板：[phase4-scene-script.md](phase-guides/phase4-scene-script.md)

### 阶段五：分镜Prompt（Day 5 上午）

场景描述 → 结构化分镜指令（含英文AI生图Prompt）。

**参数**：`--episode N`
**输出**：YAML/表格格式分镜 + 角色/场景一致性检查

详细指令和输出模板：[phase5-storyboard-prompt.md](phase-guides/phase5-storyboard-prompt.md)

### 阶段六：终审检查（Day 5 下午）

对完整40集剧本进行结构性审查。

**输出**：检查报告 + 三层需求复盘 + 交付物清单

详细指令和输出模板：[phase6-final-review.md](phase-guides/phase6-final-review.md)

---

## 元素库速查

### A - 故事类型（部分）
| 编号 | 类型 | 关键词 | 适合受众 |
|------|------|--------|---------|
| A1 | 豪门恩怨 | 财阀、继承权、假千金 | 女性25-40 |
| A4 | 复仇逆袭 | 隐忍、布局、身份反转 | 女性20-35 |
| A5 | 穿越重生 | 重回过去、先知金手指 | 女性18-35 |
| A31 | 读心异能 | 听见心声、信息差碾压 | 女性18-35 |
| A33 | 诡异规则 | 规则怪谈、生存游戏 | 男性18-30 |

### B - 核心矛盾模型（部分）
| 编号 | 矛盾模型 | 一句话结构 | 爽点来源 |
|------|---------|-----------|---------|
| B1 | 冤屈翻盘 | 被冤枉的人回来证明清白并碾压所有人 | 洗冤+复仇 |
| B4 | 信任崩塌 | 最信任的人就是最大的敌人 | 背叛+震撼 |
| B7 | 双重生者对决 | 两个都知道未来的人互相博弈 | 烧脑+棋逢对手 |
| B20 | 先婚后爱 | 被迫结婚，从互相嫌弃到真心相爱 | 甜+上头 |
| B26 | 心声暴露 | 内心想法被他人听见 | 羞耻+反转 |

### C - 目标情绪标签（部分）
| 编号 | 情绪 | 观众状态 |
|------|------|---------|
| C1 | 爽 | 肾上腺素飙升 |
| C2 | 虐 | 心揪在一起，眼泪止不住 |
| C3 | 烧脑 | 暂停回去看前面的细节 |
| C4 | 甜 | 嘴角不自觉上扬 |
| C5 | 解气 | 坏人被收拾时拍手叫好 |
| C6 | 震撼 | 反转时大脑空白一秒 |
| C9 | 上头 | 停不下来，一口气看完 |

**组合公式**：故事类型(A__) + 核心矛盾(B__) + 目标情绪(C__)

完整元素库：[elements-library.md](phase-guides/elements-library.md)

---

## 核心原则

1. **节奏第一**：按秒思考，前3秒定生死
2. **三层覆盖**：刺激/共情/逃离，至少一层做到极致
3. **工程化写作**：剧本是可执行的工程文档
4. **人只做决策/审美/创意**：不写文档、不做格式
5. **画面可生成性**：写每句时都想"AI能画出这个吗"
6. **允许回退**：任一节点不过审，回滚修改

完整SOP原则：[sop-principles.md](phase-guides/sop-principles.md)

---

## 支持文件

| 文件 | 用途 | 何时加载 |
|------|------|---------|
| [phase-guides/elements-library.md](phase-guides/elements-library.md) | A/B/C完整元素库 | 查看元素库时 |
| [phase-guides/sop-principles.md](phase-guides/sop-principles.md) | SOP核心原则和分工说明 | 查看SOP时 |
| [phase-guides/output-templates.md](phase-guides/output-templates.md) | 所有阶段输出格式汇总 | 查看模板时 |
| [phase-guides/phase1-topic-selection.md](phase-guides/phase1-topic-selection.md) | 阶段一详细指令 | 执行阶段一时 |
| [phase-guides/phase2-framework.md](phase-guides/phase2-framework.md) | 阶段二详细指令 | 执行阶段二时 |
| [phase-guides/phase3-episode-outline.md](phase-guides/phase3-episode-outline.md) | 阶段三详细指令 | 执行阶段三时 |
| [phase-guides/phase4-scene-script.md](phase-guides/phase4-scene-script.md) | 阶段四详细指令 | 执行阶段四时 |
| [phase-guides/phase5-storyboard-prompt.md](phase-guides/phase5-storyboard-prompt.md) | 阶段五详细指令 | 执行阶段五时 |
| [phase-guides/phase6-final-review.md](phase-guides/phase6-final-review.md) | 阶段六详细指令 | 执行阶段六时 |
| [templates/](templates/) | 各阶段参考模板文件（7个） | 需要参考详细格式时 |

## 文件命名规范

建议的输出文件命名：
```
阶段一-选题定型.md
阶段二-故事框架.md
阶段三-分集梗概-第1集.md
阶段四-场景脚本-第1集.md
阶段五-分镜Prompt-第1集.md
阶段六-终审报告.md
```

