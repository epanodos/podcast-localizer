# 架构参考与下一阶段

## 参考而非整体替换

- [VideoLingo](https://github.com/Huanshere/VideoLingo)：借鉴术语、翻译、字幕与配音分层，不采用视频对齐约束强行拉伸播客。其README明确列出分人/缓存/配音局限。
- [SoniTranslate](https://github.com/R3gm/SoniTranslate)：借鉴配音与输出模块分离，不直接迁入全部部署栈。
- [WhisperX](https://github.com/m-bain/whisperX)：借鉴转录、对齐、分人分步；重叠语音和身份并非可靠真值。
- [IndexTTS](https://github.com/index-tts/index-tts)：区分音色、情绪与文本接口；固定版本再验证，不把新版文档参数套到旧环境。
- [Prefect缓存](https://docs.prefect.io/v3/concepts/caching)与[重试](https://docs.prefect.io/v3/how-to-guides/workflows/retries)：借鉴任务输入/代码缓存和局部重试。不增加Prefect云依赖。

这些是公开文档/部分代码层面的参考，没有在本次发布中逐个部署性能对比。

## 0.1公开范围

已有脚本提取、人工夹具测试、Skill、制作规范、故障案例及安装限制说明。保留已知接口差异，不用空目录假装新架构完成。

## 按优先级迁移

1. IndexTTS原版可重复接入：独立运行库安装、固定commit/权重清单，替换或公开必要的aux_paths适配；干净环境短样本验收。
2. 统一合成/审核schema：先做显式转换器，源覆盖和单位映射可追踪；预审前冻结。
3. 可配置词表、说话人数量、编辑模板和审核角色：保留当前测试基线，新增配置变化失效测试。
4. 链接/音源、ASR、分人接入：每步可独立失败和恢复，保留源文件与证据；不保证任意网站可下载。
5. Agent调度：宿主实际接口驱动翻译/审核，区分工具进程与语义任务；重启后可续接。
6. 整期验收：无用户中途试听，包含一次人为中断与局部返工，最终所有文件可用。

速度优化后置于正确性：单次模型加载、只重做失败单元、避免GPU竞争；按说话人分组等优化先实验。计时区分下载、ASR、Agent、TTS、检查、重试与等待，不从短样本外推整期承诺。
