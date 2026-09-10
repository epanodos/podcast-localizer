# 架构与数据契约

## 三层

1. Agent：来源核查、语义翻译、朗读分段、疑点诊断和实际审核。
2. 本地执行器：只执行声明任务，保存输入输出哈希、日志、进程、尝试次数与耗时。
3. 音频与检查工具：合成、PCM拼接、文本封装、结构与证据检查。

当前没有通用URL→成品总入口。目录采用现有pipeline/tools而非空的微服务分层；待真实调用接口稳定后再提取安装包。

## 两套现存计划格式

现已提供 `python tools/plan_adapter.py --input RENDER_PLAN --output NEW_REVIEW_PLAN`。它保留原字段及扩展字段，为每个单位增加等值zh_text和字符串source_ids，冲突即失败；显式readings必须原样拼回正文。输出拒绝覆盖，打印输入/输出SHA-256。应在预审前运行，两份文件分别冻结。转换不生成章节、源清单、审核证据，也不从信息不足的审核计划猜测合成参数；当前仅支持合成计划到审核视图。

合成计划`schema_version:1`：units包含id、speaker(A/B)、text、en_text、source_start、source_end、source_segment_ids；可有source_turn_ids、reuse。可选reading_units为{id,parent_id,text}，按父顺序拼回必须等于原文。例子见examples/plan.json。

审核计划：units使用zh_text及source_id/source_ids，另带reading_units、章节与覆盖证据。具体必需项由tools/check_production.py校验，完整人工夹具在tools/test_check_production.py和test_production_v04.py。它与合成计划尚未合并，接入方应在生成前显式转换并冻结两者，禁止审核后补字段伪称旧审核有效。

## 产物

- 原件与转录：源时间，不覆盖原件。
- 语义计划：原文与译文对应，不用ASR碎片强迫逐句翻译。
- 朗读计划：真正送入引擎的文本；制作备注不是朗读内容。
- 单元WAV、key及journal：音色、文本、参数、运行库等缓存证据。
- master、timing、bilingual、transcript：来自真实PCM长度的成品时轴。
- 最终音频、简介、章节、报告：交付版本全部绑定同一清单。

通用封装器tools/package_episode.py已提取。调用：`python tools/package_episode.py --plan PLAN --units-dir UNITS --chapters CHAPTERS --output-dir NEW_OUTPUT`。chapters为含unit_id/title/summary的有序列表。原媒体可选，使用--original-media指定含segments的清单，--media-root指定相对路径根；每项含anchor（before:ID或after:ID）、path、sha256、source_start/source_end。无原媒体时直接拼中文。

默认同人额外间隔120ms、换人200ms，可用--same-speaker-gap-ms与--speaker-change-gap-ms调整；内部静音保持原样。使用实际样本数计算时间，避免非整数采样间隔积累误差。输出目录必须不存在；MP3真峰值超过--true-peak-limit（默认−1dBTP）保留失败候选和QA，不生成完成manifest。manifest只证明封装，不代表全制作验收。简介使用prepare_delivery.py在另一新目录生成并审核后再交付。

## 局部失效规则

修改简介只重做简介与相关审核。修改间隔重拼接并更新字幕/章节/编码。修改一个朗读单元只重合成受影响单元。修改某人声线使该声线相关音频失效。源变更重新核查依赖源内容/时间的产物。

现有合成器缓存不匹配会明确报错，**不会自动迁移缓存或返修**。使用新输出目录和明确reuse资产；人工/Agent核查reuse对应文本与声线，文件存在不证明复用正确。已认可PCM不得覆盖。

## 监督和恢复

run-all是同步执行器，可被宿主挂起到后台；机器关闭时不运行。observe是观察器，不是定时服务。宿主需有实际调度入口。

监督检查已完成数量、产物hash、进程、日志和错误。仅日志增长不证明制作有进展。进程存活则观察；退出且未完成则诊断；无进程且有待办则负责人调度下一步。记录了PID但身份不确定时不杀进程。

中断恢复：读取状态→核对进程→校验输入/完成记录/输出→只处理未完成项。损坏WAV不复用，失败保留日志。目录内锁和GPU共享锁只保护本执行器启动的工作。

## 公开与私人工作区

公开代码不是生产资料库。私人工作区独立备份源音频、模型清单、认可PCM、译文、报告和登记表。Git保存代码与受控文本；不追踪的媒体需要另行备份。公开版修改不自动同步到旧生产系统。
