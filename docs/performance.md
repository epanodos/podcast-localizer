# 8GB 消费级显卡性能优化与 48 期实战笔记

在「倾听远方」V2 量产改造初期，我们在单张 **RTX 5060 Laptop GPU（8GB 显存）+ 16GB 系统内存** 的日常办公笔记本上遇到三大瓶颈：
1. **合成太慢**：首集实测 `RTF = 2.70 – 3.35`（做一期 50 分钟播客要跑近 3 小时）。
2. **显存打满触发 WDDM 换页**：峰值显存高达 `7889 / 8151 MiB（96.8%）`，GPU 利用率却只有 40%，而且本机内存吃紧。
3. **影响日常使用**：后台跑合成时前台浏览器/文档掉帧，且桌面软件（浏览器、聊天软件等）在 Windows 下会被 `nvidia-smi` 标成 `C+G`，反复误触 GPU 忙锁。

通过 `pipeline/tts_perf.py` 和 `pipeline/config.py` 中的 **5 项工程改造**，这些问题全部被系统性解决，并在随后 **48 期**长播客连续交付中得到充分验证。

---

## 一、5 项核心优化拆解

### 1. 按说话人分组渲染，最后严格按原序拼接
- **根因**：IndexTTS-2 默认只在对象上缓存单槽 `cache_spk_audio_prompt`。双人对谈播客几乎每句话都在 A/B 之间切换，导致几乎**每一句**都要重新加载参考音频、重新跑 `w2v-bert` 与 `campplus` 声纹特征提取。
- **改造**：`tts_perf.grouped_render` 将待渲染队列按 `speaker` 分组排序（先一口气渲完所有 A，再渲完所有 B，再渲嘉宾 C），全部写完单句 WAV 后，再严格按照 `render_plan.json` 的原始对话顺序组装 `master.wav`。

### 2. 预计算全部声纹条件后，立刻释放前端编码器
- **根因**：所有说话人的参考音频在渲染期间是固定的，提取完 conditioning 后，`w2v-bert`、`campplus` 和特征提取器在整个合成阶段其实不再被需要，却长期霸占显存。
- **改造**：`tts_perf.precompute_and_release_encoders` 在首句前一次性算好 A/B/C 的全部 conditioning 张量并缓存在内存中，随后立刻 `del tts.semantic_model, tts.campplus_model, tts.extract_features` 并触发 `gc.collect()` + `torch.cuda.empty_cache()`。**注意不要卸载到 CPU 内存**，在 16GB 内存笔记本上直接释放才最稳。

### 3. 跳过未使用的 `QwenEmotion` 0.6B 模型 + `mmap` 加载权重
- **根因**：播客中文克隆使用参考音色自然韵律，不走文本情绪向量分支，但默认初始化仍会加载一个独立的 0.6B `QwenEmotion` 模型。
- **改造**：在非 `baseline` 模式下，初始化阶段跳过 `QwenEmotion` 加载，同时临时打开 `torch.utils.serialization.config.load.mmap = True`，显著降低启动时的内存尖峰与显存占用（整卡峰值显存压至 **`~5.8 GB`**，彻底告别 WDDM 换页）。

### 4. `grouped_fast` 生产默认档位（`num_beams=1` + CFM 15 步）
- **根因**：默认 beam search 与较多扩散步数在长播客批量场景下边际听感增益极小，但显著拉长解码耗时。
- **改造**：`mode="grouped_fast"`（生产验证组 B 默认值）在保留参考音色与自然停顿的前提下，将解码设为 `num_beams=1`、CFM 扩散步数设为 `15`。
- **实测收益**：在保持自然听感无退化的前提下，实测 RTF 从 **`2.70–3.35`** 稳定压至 **`1.20–1.50`**（40–60 分钟整期单卡只需约 50–80 分钟即可交付）。

> 如希望对比不同档位，可通过 `python localizer.py render --episode <slug> --mode baseline|grouped|grouped_fast|accel|compile` 自由切换。

### 5. 后台低优先级 + Windows WDDM 真算力检测
- **前台流畅**：`asr` 和 `render` 子进程在 Windows 下统一附带 `BELOW_NORMAL_PRIORITY_CLASS`，保证浏览器、编辑器与输入法永远优先响应。
- **消除 GPU 锁误判**：`config.ensure_cuda_idle()` 先查 `nvidia-smi -q -x`；当发现 `C+G` 混合进程时，在 Windows 下追加查询 `Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine` 中 `engtype_(Compute|Cuda)` 利用率 `> 0` 的 PID，只拦截真正的 CUDA 计算任务，绝不再被桌面图形软件误阻塞。

---

## 二、48 期量产阶段实测记录（节选）

以下数据均来自同一台 RTX 5060 Laptop（8GB）真实交付归档：

| 批次 | 集数 | 平均实测 RTF | 备注 |
|---|---|---|---|
| V2 改造前基准 | 1 集（009 初段） | `2.70`（局部至 `3.35`） | 显存峰值 `7.9 GB` |
| 第一辑（009–016） | 8 集 | **`1.54`** | 含 009 旧缓存过渡，显存峰值降至 `5.8 GB` |
| 第二辑（017–021） | 5 集 | **`1.45`** | 全程 `grouped_fast` 稳定运行 |
| 第三辑（022–025） | 4 集 | **`1.41`** | 无人值守队列连续消费 |
| 第四辑（026–031） | 6 集（含 79 分钟超长期） | **`1.38`** | 单集最高 79:18 一次跑通 |
| 第五辑（037–040） | 4 集 | **`1.25`** | 单集最低实测 **`1.18`** |
