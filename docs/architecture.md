# V2 双轨架构与数据契约

## 一、工作区目录结构

所有生产素材与中间状态都保存在可配置的 `workspace` 目录（默认 `./work`，被 `.gitignore` 忽略），与工具代码彻底隔离：

```text
work/
├── voices/                         # 项目级参考声线（15秒干净单声道 WAV）
├── state/
│   ├── episode-registry.json       # 已交付成品原子登记表
│   ├── gpu_queue_status.json       # 队列守护进程实时看板（含 RTF / ETA）
│   └── logs/                       # 守护进程任务日志
├── deliveries/                     # 最终成品交付目录
│   └── 001 第一期标题/
│       ├── final.mp3               # 两遍 EBU R128 母带（-16 LUFS / <= -1.1 dBTP）
│       ├── 节目简介.md              # 标准结构化节目简介与章节导航
│       ├── bilingual.md / .json    # 成品真实时间轴双语逐段稿
│       ├── chinese.srt             # 对齐成品音频的中文字幕
│       └── show_notes.md / .json   # 章节摘要与时间码
└── episodes/
    └── <episode-slug>/
        ├── episode.json            # 单集元信息与可选单集声线覆盖
        ├── voice_references/       # 可选：本期嘉宾参考声线（如 guest_C.wav）
        ├── input/source.mp3        # 原版节目音频
        ├── asr/                    # transcript.json / .srt / receipt.json / progress.json
        ├── editorial/              # metadata.json / chapters.json / prose.json
        ├── engine/
        │   ├── final_plan.json     # 经翻译与审校润色后的中文分句计划（输入）
        │   ├── reading_breaks.json # 可选：超长句人工指定朗读切分
        │   ├── source_inserts.json # 可选：需要原样保留的原音片段锚点
        │   ├── render_plan.json    # preflight 冻结后的朗读计划（含 reading_units）
        │   └── preflight.json      # 预检回执与哈希指纹
        └── output/
            ├── render/             # units/*.wav + manifest.journal.jsonl + master.wav
            ├── qa/report.json      # 单条音频波形体检报告
            └── mastered/           # 自适应停顿拼接 + 两遍 EBU R128 成品母带
```

---

## 二、核心数据契约

### 1. 译稿与朗读计划（`engine/final_plan.json`）

```json
{
  "schema_version": 1,
  "units": [
    {
      "id": "u001",
      "speaker": "A",
      "text": "欢迎回来。今天我们聊聊为什么好问题往往比标准答案更有生命力。",
      "en_text": "Welcome back. Today we talk about why good questions outlive standard answers.",
      "source_start": 0.0,
      "source_end": 4.2,
      "source_segment_ids": [1]
    }
  ]
}
```

- `id`：唯一安全标识符（如 `u001`）。
- `speaker`：任意合法声线名（如 `A`、`B`、`C` 或 `Host1`），只需在 `project.json` 的 `speakers` 或单集 `voice_references/` 中有对应 WAV 即可。
- `reuse`（可选）：指向一段已验收的既有 WAV，渲染时跳过 TTS 直接复用。

### 2. 语义分段与专名保护（`preflight`）

`pipeline/core.py` 沿用并升级了经 48 期验证的 **V8 语义动态规划分段**：
- 仅在中文强语义标点（`。！？；`）处切分，目标意群长度围绕 `80` tokens，硬上限 `120` tokens，且必须满足 `tokenizer.split_segments(..., 120)` 内部块数 `== 1`（防止 TTS 底层静默乱切导致吞字、重复或腔调断裂）。
- 强制校验 `protected_terms` 词表：**绝不允许任何专有名词在阅读意群或相邻单元之间被拦腰截断**。
- 如果某个单句不带句号且超过 120 tokens，可在 `engine/reading_breaks.json` 中显式指定 `{"u010": ["前半意群，", "后半意群。"]}`，且严格校验拼接后一字不差。

### 3. 内容哈希缓存、断点续跑与崩溃自愈

每个单元的缓存键 `unit_key` 由以下全部输入规范哈希生成：
- 单元中文文本 + 朗读意群切分 + 说话人标签；
- 参考音频文件内容 SHA-256；
- TTS 运行库代码哈希、权重清单与渲染档位（`v2_mode`）；
- 当前生效的 `glossary` 与 `protected_terms`。

**保障机制：**
- 任何单句文本、参考音、词典或渲染档位变更，只会让受影响的单元缓存失效，其余未改动单元直接复用。
- 每完成一条单元先写临时 WAV、校验 PCM 可完整解码后原子重命名，再 `fsync` 追加到 `manifest.journal.jsonl`。
- 若机器断电或进程被强杀，下次 `render` 启动时 `recover_uncommitted()` 会自动清理截断的 journal 尾行，并将未提交的半成品隔离移入 `output/render/interrupted/`，安全无损续跑。

### 4. 自适应母带与原音插片（`mastering`）

- **净停顿对齐**：先检测前后两条 WAV 实际语音边界（`-40 dBFS` 阈值），再用目标停顿减去已有首尾静音，保证实际听感节奏一致：
  - 同说话人：`125 ms`
  - 换说话人：`235 ms`
  - 引语起止：`330 ms`
  - 章节开头：`650 ms`
- **防爆音处理**：每段首尾施加 `7 ms` 线性淡入淡出。
- **原音插片**（可选 `engine/source_inserts.json`）：可在任意 `after_unit_id` 后从原音频截取真实历史录音/音乐片段并淡入淡出无缝嵌入：
  ```json
  [
    {"after_unit_id": "u042", "start": 512.4, "end": 521.0}
  ]
  ```
- **两遍响度校准**：使用 FFmpeg `loudnorm` 两遍线性模式归一化至 `-16 LUFS`，并对编码后的最终 MP3 复测 EBU R128 真峰值（`≤ -1.1 dBTP`），若编码器引入微小偏移则自动标量微调校准。
