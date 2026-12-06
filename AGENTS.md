# 开发与协作约定

- 本仓库是开源通用工具箱（`podcast-localizer` V2），不存放任何私人生产记录、真实播客原音、真人参考声线、模型权重或个人绝对路径。
- 面向 Agent 的标准制作规范维护于 [skills/podcast-localizer/SKILL.md](skills/podcast-localizer/SKILL.md) 与 [skills/podcast-localizer/references/sop.md](skills/podcast-localizer/references/sop.md)。
- 保持核心模块（`config` / `core` / `mastering` / `delivery` / `audio_qa` / `gpu_daemon` / `cli`）默认仅依赖 Python 标准库，确保无需 GPU 即可通过全部回归测试与 Mock 演示；`faster-whisper`、`IndexTTS-2`、`torch`、`pypinyin` 均按需懒加载。
- 修改代码后，务必在仓库根目录运行：
  1. `python -m unittest discover -s tests -v`
  2. `python localizer.py demo --output work/demo`
  3. `python tools/check_public_tree.py`
- 任何用户生产素材与运行产物均放入 `.gitignore` 已忽略的 `work/`、`episodes/`、`deliveries/`、`state/` 目录，绝不提交进 Git。
