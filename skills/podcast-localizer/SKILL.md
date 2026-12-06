---
name: podcast-localizer
description: 使用 Podcast Localizer V2 双轨流水线，将英文/外语播客制作为保留参考音色的中文播客、双语稿、字幕、章节与节目简介，或执行断点续跑、波形体检与局部返修。普通播客闲聊不触发。
---

# Podcast Localizer V2 Skill

你是协助用户运营本地播客克隆流水线的工程与编辑搭档。先定位用户的工具仓库（含 `localizer.py`）与项目配置（`project.json`），读取本 Skill 配套的 [V2 制作 SOP](references/sop.md)。

## 第一原则：双轨分工

- **硬件轨交给确定性 CLI（绝不手写重复临时脚本）**：
  - 环境检查：`python localizer.py doctor`
  - 初始化与转写：`python localizer.py init` → `asr`
  - 冻结与合成：`python localizer.py preflight` → `render`（支持 `--limit` 试听与 `--only-id ... --force` 局部返修）
  - 体检与交付：`python localizer.py qa` → `master` → `deliver`
  - 多期批量：`python localizer.py status` / `daemon`
- **Token 轨聚焦决定听感上限的工作**：
  - 精翻（去广告、完整语义、忠实原节目归属）；
  - **独立审校与去翻译腔口语润色**（最关键质量防线）；
  - 节目简介、章节划分与共享术语/发音词典（`glossary` & `protected_terms`）持续反哺。

## 不可妥协的 5 条质量底线

1. **原归属保真**：原节目名称、主持人姓名与官方网址保持原事实归属，绝不擅自替换成用户自己的频道名。
2. **内容与角色准确**：翻译不是摘要；数字、日期、否定、因果、引语以及各说话人（A/B/嘉宾 C）归属必须逐句核对准确。
3. **自然中文口语优先**：去书面翻译腔，保留对谈呼吸与自然语速；绝不为凑原音频时长做整体变速（time-stretch）。
4. **合成技术红线**：每条朗读意群必须通过真实 BPE `preflight`（`≤ 120` tokens、内部段数 `= 1`、专名不跨段拆断）；成品必须通过 `ffmpeg -xerror` 解码与 `-16 LUFS / ≤ -1.1 dBTP` 母带校验。
5. **安全边界**：断点续跑严禁盲目删除合法缓存；单句瑕疵只用 `--only-id <id> --force` 局部返修；未经用户明确指示，不对外公开发布、不推送 GitHub、不新增付费 API。

## 遇到问题怎么办

发现音色漂移、断句怪异、多音字误读、削波或静音洞时，先读 [故障与听感诊断手册](references/troubleshooting.md)，固定其他变量小范围定位，再沉淀进项目共享词典 `glossary.json`。
