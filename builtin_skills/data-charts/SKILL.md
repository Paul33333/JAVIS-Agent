---
name: data-charts
description: 用 Python（matplotlib / pandas）把数据做成清晰、好看、中文不乱码的图表，并用 dra-look 亲眼检查后再交付。当任务需要画图、做可视化、出图表、展示趋势 / 对比 / 构成 / 分布时使用。
---

# 数据图表

## 1. 先定图，再画图

先想清楚这张图要让读者看到**哪一个结论**，把这个结论写成标题（“A 公司份额三年翻倍”，而不是“市场份额”）。然后按要表达的关系选图：

| 要表达的 | 用 | 避免 |
|---|---|---|
| 随时间的变化 | 折线图（≤ 5 条线） | 太多线挤在一起 → 拆成小多图 |
| 类别之间比大小 | 条形图（按数值排序；类别名长就用横向条形图） | 3D、饼图比大小 |
| 占整体的比例 | 堆叠条形图；只有 2–4 类时可用环形图 | 超过 5 块的饼图 |
| 两个变量的关系 | 散点图（可加趋势线） | 双 Y 轴（容易误导） |
| 分布 | 直方图 / 箱线图 | |

## 2. 用统一的样式

```python
import sys; sys.path.insert(0, "/home/user/skills/data-charts/scripts")
import matplotlib.pyplot as plt
from chart_style import setup, PALETTE, ACCENT, MUTED, source_note, save

setup()  # 中文字体、配色、网格、DPI —— 画图前调用一次
fig, ax = plt.subplots()
ax.plot(years, values, color=ACCENT, marker="o")
ax.set_title("全球储能装机五年增长 4 倍")
ax.set_ylabel("GWh")
source_note(fig, "来源：IEA《Energy Storage 2026》")
save(fig, "outputs/storage_growth.png")
```

- 第一次调用 `setup()` 时，如果沙箱里没有中文字体，会自动安装（可能要几十秒）——之后就快了。脚本会打印用的是哪个字体。
- 要强调的系列用 `ACCENT`，作为背景对比的系列用 `MUTED`（灰色），不要所有系列都抢眼。
- 数字要有单位；数据点少时直接在柱子 / 点上标数值（`ax.bar_label(bars, fmt="%.1f")`），而不是让读者去对 Y 轴。
- 条形图的 Y 轴从 0 开始。坐标轴刻度太密就旋转或减少刻度。
- 每张图都标来源（`source_note`）。

## 3. 一定要看一眼

保存之后**必须**用 `dra-look outputs/xxx.png` 亲眼检查，再交付：中文是不是方框、文字有没有重叠或被截断、图例有没有挡住数据、颜色能不能区分。有问题就改了重画——不要把没看过的图交给用户。

## 4. 交付

- 图存到 `outputs/`（用户会看到结果卡片），文件名用英文和连字符。
- 一张图一个结论；同一份报告里的多张图风格保持一致。
- 回答里用一句话说出每张图的结论；数据来自计算时，把处理数据的脚本也存在 `outputs/` 或 `data/`，方便复现。
