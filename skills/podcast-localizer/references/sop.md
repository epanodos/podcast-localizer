# V2 双轨播客制作与维护 SOP

本流程沉淀自 48 期完整长播客的真实制作实践，适用于任意 AI 编码 Agent（Claude Code、Codex、Cursor、Antigravity）或多人协作。

---

## 一、角色与分工建议

如果使用支持多子 Agent 的工具，建议按工作性质分配不同强度/速度的模型档位（不绑死具体厂商模型名）：

| 工位 | 建议能力档位 | 核心职责 |
|---|---|---|
| **主控调度** | 中等 / 快速模型（1 路） | 看 `localizer.py status` 看板、派发翻译/审校任务、验收结果、推进下一阶段 |
| **精翻 Worker** | 性价比均衡模型（3–5 路并发） | 按 600–800 英文词分包翻译，去动态广告，保持翻译进度领先 GPU ≥ 2–3 集 |
| **独立审校 + 口语润色** | **高推理/强语言模型（2–3 路）** | **核心质量工位**：对照英文原稿逐句核查漏译、数字、日期、否定、因果与说话人归属；把书面译文打磨成自然双人对谈口语 |
| **简介与章节编辑** | 轻量快速模型 | 基于定稿译文生成 `editorial/metadata.json`、`chapters.json`、`prose.json` |
| **硬件执行轨** | **无模型（纯 CLI / 守护进程）** | `asr`、`preflight`、`render`、`qa`、`master`、`deliver`、`daemon` 全部走脚本 |

---

## 二、标准 5 步生产闭环

### 第 1 步：初始化与转写（短 GPU 任务优先）
```shell
python localizer.py init --episode <slug> --audio <path> --number <NNN> --title "<中文标题>"
python localizer.py asr --episode <slug>
```
- 批量制作时，先集中用几分钟连续跑完多集的 `asr`，立刻把英文原稿释放给翻译工位。

### 第 2 步：精翻 → 独立审校与口语润色（Token 轨）
1. 读取 `asr/transcript.json`，识别并剔除插播动态广告，明确说话人映射（A / B / 嘉宾 C）。
2. 按完整语义轮次翻译为 `engine/final_plan.json`（参考 `examples/plan.json`）。
3. **独立审校清单**：
   - 有无漏译整句或把长段压缩成摘要？
   - 年份、数字、否定词（not/never/rarely）、因果关系与人称是否准确？
   - 原节目名、主持人与网址是否保留原归属？
   - 读出来是否像真人在播客里聊天（去掉“的……的”“进行了一个……”等翻译腔）？
   - 出现新专名或容易读错的多音字，是否已加入项目共享词典 `glossary.json`？
4. 同步准备好 `editorial/metadata.json`、`editorial/chapters.json`、`editorial/prose.json`。

### 第 3 步：真实 BPE 预检冻结
```shell
python localizer.py preflight --episode <slug>
```
- 放行标准：`max_tokens <= 120`、所有 `protected_terms` 不断词、生成 `engine/render_plan.json`。
- 遇到超长无句号独白报 `Needs explicit semantic split` 时，在 `engine/reading_breaks.json` 为该单元手工指定自然停顿子句后重试 `preflight`。

### 第 4 步：分组渲染、波形体检与局部返修
```shell
python localizer.py render --episode <slug>
python localizer.py qa --episode <slug>
```
- 新项目或新声线首集，建议先加 `--limit 5` 试听 5 条再跑全集（断点续跑自动复用缓存）。
- 查看 `output/qa/report.json` 中的 `flagged_units`：
  - 优先抽听标有 `inner_silence_hole`、`clipping`、`abrupt_tail_cutoff` 或 `pace_outlier` 的单元；
  - 需要修改时，调整文本或词典后仅局部重合成异常句：
    ```shell
    python localizer.py render --episode <slug> --only-id u012 --force
    ```

### 第 5 步：母带处理、交付与词典反哺
```shell
python localizer.py master --episode <slug>
python localizer.py deliver --episode <slug>
```
- 每交付 3–5 期，创作者抽听开头与中段 2–3 分钟；将发现的专名误读或译名统一规则沉淀进共享 `glossary.json`，后续集数自动继承。

---

## 三、跨会话一键接力口令

新开 AI 会话继续批量制作时，可直接对 Agent 说：

> 请读取本仓库 `skills/podcast-localizer/SKILL.md` 与 `references/sop.md`，运行 `python localizer.py status` 检查当前工作区进度，按 V2 双轨 SOP 继续推进未完成剧集的翻译、审校、预检、体检与交付。
