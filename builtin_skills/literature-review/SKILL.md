---
name: literature-review
description: 学术文献调研与综述：系统检索论文（arXiv、Crossref、学术网站），筛选、精读，按主题而不是按论文写出带规范引用的综述，并附论文对比表。当用户要“文献综述 / related work / 查论文 / 某个领域的研究进展、前沿、代表性工作”时使用。
---

# 文献综述

## 铁律

**每一篇被引用的论文都必须是你用工具实际查到的**，带可点的 URL 或 DOI。绝不凭记忆补论文、作者、年份或数字——查不到就说查不到。

## 流程

### 1. 定范围（写进 TODO.md）
研究问题是什么、时间范围（默认近 3 年 + 奠基性工作）、要覆盖哪些子方向。范围不清楚又能问用户时就先问；不能问就自己定一个合理范围，并在回答里写明。

### 2. 检索 —— 多个关键词、多个来源

```bash
# 学术库：arXiv + Crossref，自动按 DOI / 标题去重，带被引数和摘要开头
python3 skills/literature-review/scripts/paper_search.py "query in English" --max 15 --since 2023
python3 skills/literature-review/scripts/paper_search.py "query" --output json > data/papers_q1.json

# 网页检索，限定在学术站点
dra-search "query survey 2025" --include-domains arxiv.org,openreview.net,aclanthology.org,dl.acm.org,ieeexplore.ieee.org,nature.com,sciencedirect.com
```

- 用 3–6 组关键词：同义词、上位概念 / 下位概念、方法名、数据集名。学术检索用英文关键词效果好得多（中文课题也要翻译过去查）。
- 先找 **1–2 篇近期综述（survey / review）**，顺着它们的引用补齐代表性工作。
- 把候选论文记到 `research/papers.md`：编号、标题、作者、年份、会议 / 期刊、链接、被引数、一句话贡献、是否精读。

### 3. 筛选
按相关性、影响力（被引数、发表地）、时效性挑出 8–20 篇核心论文。预印本要注明“预印本，未经同行评审”。

### 4. 精读
用 `dra-open-url` 读摘要页或全文（arXiv 用 `https://arxiv.org/abs/<id>`，需要细节时读 `https://arxiv.org/html/<id>`）。每篇提取：解决什么问题、方法核心、数据 / 实验设置、主要结果（带数字）、局限。
核心论文超过 8 篇时，用并行子智能体分批精读（每个子智能体 3–5 篇，`--context` 里写明要提取的字段和输出文件），自己做汇总。

### 5. 综合 —— 按主题组织，不要逐篇罗列
- **分类框架**：把工作分成 3–5 个技术路线 / 流派，说明划分依据。
- **对比表**：论文 × {方法、数据 / 场景、关键结果、局限}。
- **发展脉络**：关键转折点和推动它们的工作。
- **共识与分歧**：哪些结论多篇论文互相印证，哪些结论有矛盾、可能的原因。
- **开放问题与趋势**：明确是你的判断，并说明依据。

### 6. 引用格式
正文用编号 `[1]`，文末「参考文献」按编号列出：

```
[1] 作者1, 作者2, 作者3 et al. 论文标题. 会议或期刊, 年份. https://doi.org/... 或 https://arxiv.org/abs/...
```

## 交付
综述写到 `outputs/`（Markdown；用户要报告时可配合 `research-report` 技能出 HTML），对比表也可另存 `outputs/papers.csv`。回答里给出：核心结论（3–5 条）、分类框架一句话概述、最值得先读的 3 篇及理由。
