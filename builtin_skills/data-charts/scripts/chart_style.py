"""House style for matplotlib charts — Chinese text that renders, a consistent
palette, sensible defaults, and a save() that writes a crisp PNG.

    import sys; sys.path.insert(0, "/home/user/skills/data-charts/scripts")
    from chart_style import setup, PALETTE, save
    setup()                      # once, before plotting
    fig, ax = plt.subplots()
    ...
    save(fig, "outputs/chart.png")

Run it directly to check the environment: `python3 chart_style.py`.
"""

import glob
import os
import shutil
import subprocess
import urllib.request

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402

# Ordered: the first colors carry the story; greys are for context series.
PALETTE = ["#4f46e5", "#a21caf", "#0d9488", "#ea580c", "#7c3aed", "#0284c7", "#ca8a04", "#64748b"]
ACCENT, MUTED = PALETTE[0], "#a8a29e"

CJK_FAMILIES = ["Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
                "WenQuanYi Zen Hei", "PingFang SC", "Hiragino Sans GB", "Heiti SC",
                "Microsoft YaHei", "SimHei", "Arial Unicode MS"]
# /tmp, not ~/.local: the home dir is snapshotted every turn, an 8 MB font is not worth carrying.
FONT_DIR = "/tmp/dra-fonts"
FONT_URL = ("https://github.com/googlefonts/noto-cjk/raw/main/Sans/SubsetOTF/SC/"
            "NotoSansSC-Regular.otf")


def _find_cjk_family():
    names = {f.name for f in font_manager.fontManager.ttflist}
    return next((n for n in CJK_FAMILIES if n in names), None)


def _register_new_fonts():
    for path in glob.glob("/usr/share/fonts/**/*.[ot]t[fc]", recursive=True) + \
            glob.glob(os.path.join(FONT_DIR, "*.[ot]t[fc]")):
        try:
            font_manager.fontManager.addfont(path)
        except Exception:
            pass


def _install_cjk_font():
    """apt (fast when the sandbox user has sudo) → direct download. Quiet,
    bounded, best effort."""
    if shutil.which("sudo") and shutil.which("apt-get"):
        try:
            subprocess.run("sudo -n apt-get install -y -qq fonts-wqy-microhei >/dev/null 2>&1 || "
                           "(sudo -n apt-get update -qq >/dev/null 2>&1 && "
                           "sudo -n apt-get install -y -qq fonts-wqy-microhei >/dev/null 2>&1)",
                           shell=True, timeout=180)
        except subprocess.TimeoutExpired:
            pass
        _register_new_fonts()
        if _find_cjk_family():
            return
    try:
        os.makedirs(FONT_DIR, exist_ok=True)
        dest = os.path.join(FONT_DIR, "NotoSansSC-Regular.otf")
        if not os.path.exists(dest):
            urllib.request.urlretrieve(FONT_URL, dest)
        font_manager.fontManager.addfont(dest)
    except Exception as e:
        print(f"chart_style: could not install a CJK font ({e}); Chinese text may not render")


def setup(font_scale=1.0):
    """Apply the house style. Returns the CJK font family in use (or None)."""
    family = _find_cjk_family()
    if family is None:
        _install_cjk_font()
        family = _find_cjk_family()
    plt.rcParams.update({
        "font.family": "sans-serif",
        "font.sans-serif": ([family] if family else []) + ["DejaVu Sans"],
        "axes.unicode_minus": False,          # a real minus sign, not a missing glyph
        "font.size": 11 * font_scale,
        "axes.titlesize": 14 * font_scale,
        "axes.titleweight": "bold",
        "axes.titlelocation": "left",
        "axes.labelsize": 11 * font_scale,
        "axes.labelcolor": "#44403c",
        "axes.edgecolor": "#d6d3d1",
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "axes.grid.axis": "y",
        "grid.color": "#e7e5e4",
        "grid.linewidth": 0.8,
        "axes.prop_cycle": matplotlib.cycler(color=PALETTE),
        "xtick.color": "#57534e",
        "ytick.color": "#57534e",
        "legend.frameon": False,
        "figure.figsize": (9, 5.2),
        "figure.dpi": 110,
        "savefig.dpi": 200,
        "savefig.bbox": "tight",
        "savefig.facecolor": "white",
        "lines.linewidth": 2.2,
    })
    return family


def source_note(fig, text):
    """Small grey 来源 line under the chart."""
    fig.text(0.01, -0.02, text, ha="left", va="top", fontsize=9, color="#78716c")


def save(fig, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    print(f"saved {path}")
    return path


if __name__ == "__main__":
    fam = setup()
    print(f"CJK font: {fam or 'NONE — Chinese labels will show as boxes'}")
    fig, ax = plt.subplots(figsize=(4, 2.5))
    ax.bar(["一月", "二月", "三月"], [3, -1, 4])
    ax.set_title("中文字体自检")
    save(fig, "/tmp/chart_style_check.png")
