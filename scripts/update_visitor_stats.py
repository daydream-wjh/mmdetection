#!/usr/bin/env python3
"""抓取 GitHub 官方仓库流量，累计每日历史，并生成 README 访客趋势折线图（SVG）。

数据来源：GET /repos/{owner}/{repo}/traffic/views
  - GitHub 只提供最近 14 天的每日 views（页面浏览量，PV）与 uniques（独立访客，UV）。
  - 每次运行都会把最新明细合并进 docs/assets/visitor-stats/history.json，旧日期不会被丢弃。
  - 图表展示历史中最近 30 天；数据不足 30 天时展示已有的全部天数。

用法：
  TRAFFIC_TOKEN=... python3 scripts/update_visitor_stats.py
  python3 scripts/update_visitor_stats.py --input saved-response.json   # 离线调试

令牌只从环境变量读取，不写入任何文件、不打印到日志。依赖仅 Python 标准库。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "daydream-wjh/edp-swap-macos-client"
OUTPUT_REL = Path("docs/assets/visitor-stats")
HISTORY_NAME = "history.json"
WINDOW_DAYS = 30

SVG_WIDTH = 860
SVG_HEIGHT = 372
PLOT_LEFT = 62.0
PLOT_RIGHT = 830.0
PLOT_TOP = 108.0
PLOT_BOTTOM = 312.0

FONT_FAMILY = (
    "'PingFang SC','Hiragino Sans GB','Microsoft YaHei','Noto Sans CJK SC',"
    "'Source Han Sans SC','Segoe UI',Roboto,Helvetica,Arial,sans-serif"
)

THEMES: Dict[str, Dict[str, str]] = {
    "light": {
        "background": "#ffffff",
        "border": "#d0d7de",
        "title": "#1f2328",
        "text": "#1f2328",
        "muted": "#59636e",
        "grid": "#e6eaef",
        "axis": "#c8d1da",
        "pv": "#0969da",
        "uv": "#d97706",
        "area_opacity": "0.24",
    },
    "dark": {
        "background": "#0d1117",
        "border": "#30363d",
        "title": "#e6edf3",
        "text": "#e6edf3",
        "muted": "#8b949e",
        "grid": "#1f2630",
        "axis": "#363d47",
        "pv": "#58a6ff",
        "uv": "#f0883e",
        "area_opacity": "0.30",
    },
}


class StatsError(Exception):
    """可预期的失败：网络、鉴权、响应格式或本地历史文件异常。"""


def _num(value: float) -> str:
    """SVG 坐标：保留两位小数并去掉多余的 0。"""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _resolve_token() -> str:
    for name in ("TRAFFIC_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise StatsError(
        "未找到访问令牌：请设置 TRAFFIC_TOKEN 环境变量（需要能读取该仓库 Traffic 数据的权限）。"
    )


def fetch_views(repo: str, token: str, attempts: int = 3) -> Dict[str, Any]:
    """调用 GitHub Traffic API 获取最近 14 天的 views 明细。"""
    url = f"https://api.github.com/repos/{repo}/traffic/views?per_page=100"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "edp-visitor-stats-updater",
        "Authorization": f"Bearer {token}",
    }
    last_error = ""
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise StatsError(f"GitHub Traffic API 返回的不是有效 JSON：{exc}") from None
            if not isinstance(payload, dict):
                raise StatsError("GitHub Traffic API 返回结构异常：顶层不是对象。")
            return payload
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200].replace("\n", " ")
            except Exception:
                pass
            if exc.code in (401, 403, 404):
                hint = {
                    401: "令牌无效或已过期",
                    403: "令牌无权读取仓库流量（需要 repo 权限或细粒度 Administration: read），或已触发限流",
                    404: "仓库不存在，或令牌看不到该仓库",
                }[exc.code]
                raise StatsError(f"GitHub Traffic API 返回 {exc.code}：{hint}。{detail}".rstrip()) from None
            last_error = f"HTTP {exc.code} {detail}".strip()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)
        if attempt < attempts:
            time.sleep(2 * attempt)
    raise StatsError(f"请求 GitHub Traffic API 失败（已重试 {attempts} 次）：{last_error}")


def extract_days(payload: Dict[str, Any]) -> Dict[str, Dict[str, int]]:
    """把 API 响应里的 views 数组解析成 {YYYY-MM-DD: {views, uniques}}。"""
    rows = payload.get("views")
    if not isinstance(rows, list) or not rows:
        raise StatsError("GitHub Traffic API 响应里没有 views 明细。")
    days: Dict[str, Dict[str, int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise StatsError("views 明细格式异常：条目不是对象。")
        stamp = str(row.get("timestamp", ""))
        try:
            day = date.fromisoformat(stamp[:10])
        except ValueError:
            raise StatsError(f"views 明细里的日期无法识别：{stamp!r}") from None
        views = row.get("count")
        uniques = row.get("uniques")
        if type(views) is not int or type(uniques) is not int:
            raise StatsError(f"{day.isoformat()} 的 count/uniques 不是整数。")
        if views < 0 or uniques < 0:
            raise StatsError(f"{day.isoformat()} 的 count/uniques 出现负数。")
        days[day.isoformat()] = {"views": views, "uniques": uniques}
    return dict(sorted(days.items()))


def _validate_days(raw: Any, where: str) -> Dict[str, Dict[str, int]]:
    if not isinstance(raw, dict):
        raise StatsError(f"{where}：days 字段不是对象。")
    cleaned: Dict[str, Dict[str, int]] = {}
    for key, value in raw.items():
        try:
            day = date.fromisoformat(str(key))
        except ValueError:
            raise StatsError(f"{where}：日期键无法识别 {key!r}。") from None
        if not isinstance(value, dict):
            raise StatsError(f"{where}：{key} 的记录不是对象。")
        views, uniques = value.get("views"), value.get("uniques")
        if type(views) is not int or type(uniques) is not int or views < 0 or uniques < 0:
            raise StatsError(f"{where}：{key} 的 views/uniques 不是非负整数。")
        cleaned[day.isoformat()] = {"views": views, "uniques": uniques}
    return dict(sorted(cleaned.items()))


def load_history(path: Path) -> Dict[str, Dict[str, int]]:
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StatsError(f"读取历史文件失败：{path}：{exc}") from None
    if not isinstance(document, dict) or "days" not in document:
        raise StatsError(f"历史文件格式异常（缺少 days）：{path}")
    return _validate_days(document.get("days"), str(path))


def merge_history(
    existing: Dict[str, Dict[str, int]], fresh: Dict[str, Dict[str, int]]
) -> Dict[str, Dict[str, int]]:
    """新抓到的明细覆盖同名日期；API 窗口之外的旧日期原样保留。"""
    merged = dict(existing)
    merged.update(fresh)
    return dict(sorted(merged.items()))


def build_series(
    days: Dict[str, Dict[str, int]], window_days: int = WINDOW_DAYS
) -> List[Dict[str, Any]]:
    """取最近 window_days 个自然日（截至已有最新一天），缺失的自然日按 0 补齐。"""
    if not days:
        raise StatsError("没有可绘制的访客数据。")
    parsed: Dict[date, Dict[str, int]] = {}
    for key, value in days.items():
        try:
            parsed[date.fromisoformat(key)] = value
        except ValueError:
            raise StatsError(f"历史数据里有无法识别的日期：{key!r}") from None
    earliest, latest = min(parsed), max(parsed)
    start = max(earliest, latest - timedelta(days=window_days - 1))
    points: List[Dict[str, Any]] = []
    cursor = start
    while cursor <= latest:
        record = parsed.get(cursor, {"views": 0, "uniques": 0})
        points.append(
            {
                "date": cursor,
                "views": record["views"],
                "uniques": record["uniques"],
                "recorded": cursor in parsed,
            }
        )
        cursor += timedelta(days=1)
    return points


def nice_axis(max_value: int) -> Tuple[int, int]:
    """返回 (y 轴上限, 刻度间隔)，保证刻度为整数且数量适中。"""
    if max_value <= 4:
        return 4, 1
    raw_step = max_value / 4.0
    magnitude = 10 ** math.floor(math.log10(raw_step))
    step = magnitude
    for factor in (1, 2, 3, 4, 5, 10):
        candidate = factor * magnitude
        if candidate >= raw_step - 1e-9:
            step = candidate
            break
    step = max(1, int(math.ceil(step - 1e-9)))
    top = int(math.ceil(max_value / step)) * step
    return top, step


def render_svg(points: Sequence[Dict[str, Any]], theme_name: str) -> str:
    """把每日序列画成折线图：PV 带渐变面积，UV 为第二条折线。"""
    theme = THEMES[theme_name]
    width, height = SVG_WIDTH, SVG_HEIGHT
    n = len(points)
    if n == 0:
        raise StatsError("没有可绘制的数据点。")
    first_day: date = points[0]["date"]
    last_day: date = points[-1]["date"]
    max_value = max(max(p["views"], p["uniques"]) for p in points)
    y_max, y_step = nice_axis(max_value)

    def x_at(index: int) -> float:
        if n == 1:
            return (PLOT_LEFT + PLOT_RIGHT) / 2.0
        return PLOT_LEFT + (PLOT_RIGHT - PLOT_LEFT) * index / (n - 1)

    def y_at(value: float) -> float:
        return PLOT_BOTTOM - (PLOT_BOTTOM - PLOT_TOP) * value / y_max

    xs = [x_at(i) for i in range(n)]
    pv_xy = [(xs[i], y_at(p["views"])) for i, p in enumerate(points)]
    uv_xy = [(xs[i], y_at(p["uniques"])) for i, p in enumerate(points)]

    def fmt_pairs(coords: Sequence[Tuple[float, float]]) -> str:
        return " ".join(f"{_num(x)},{_num(y)}" for x, y in coords)

    subtitle = (
        f"GitHub 官方流量 · 最近 {n} 天 · 截至 {last_day.isoformat()}（UTC）"
    )
    description = (
        f"{first_day.isoformat()} 至 {last_day.isoformat()}（UTC）共 {n} 天："
        f"每日页面浏览量（PV）与每日独立访客数（UV）的折线图。"
    )
    footer = "数据来源：GitHub Traffic API · GitHub Actions 每日自动更新"

    out: List[str] = []
    add = out.append
    add(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="chart-title chart-desc">'
    )
    add('  <title id="chart-title">访客趋势折线图</title>')
    add(f'  <desc id="chart-desc">{escape(description)}</desc>')
    add("  <defs>")
    add(
        f'    <linearGradient id="pv-area" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{theme["pv"]}" stop-opacity="{theme["area_opacity"]}"/>'
        f'<stop offset="100%" stop-color="{theme["pv"]}" stop-opacity="0"/></linearGradient>'
    )
    add(
        f'    <clipPath id="card"><rect x="0.5" y="0.5" width="{width - 1}" '
        f'height="{height - 1}" rx="16"/></clipPath>'
    )
    add("  </defs>")
    add(
        f'  <g font-family="{FONT_FAMILY}">'
    )
    add(
        f'    <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="16" '
        f'fill="{theme["background"]}"/>'
    )
    add('    <g clip-path="url(#card)">')

    # 横向网格线与 y 轴刻度
    tick = 0
    while tick <= y_max:
        y = y_at(tick)
        color = theme["axis"] if tick == 0 else theme["grid"]
        add(
            f'      <line x1="{_num(PLOT_LEFT)}" y1="{_num(y)}" x2="{_num(PLOT_RIGHT)}" '
            f'y2="{_num(y)}" stroke="{color}" stroke-width="1"/>'
        )
        add(
            f'      <text x="{_num(PLOT_LEFT - 12)}" y="{_num(y + 4)}" text-anchor="end" '
            f'font-size="11" fill="{theme["muted"]}">{tick}</text>'
        )
        tick += y_step

    # PV 面积与两条折线
    if n >= 2:
        area = (
            f"M {_num(pv_xy[0][0])} {_num(PLOT_BOTTOM)} "
            + " ".join(f"L {_num(x)} {_num(y)}" for x, y in pv_xy)
            + f" L {_num(pv_xy[-1][0])} {_num(PLOT_BOTTOM)} Z"
        )
        add(f'      <path d="{area}" fill="url(#pv-area)"/>')
        add(
            f'      <polyline points="{fmt_pairs(pv_xy)}" fill="none" stroke="{theme["pv"]}" '
            f'stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>'
        )
        add(
            f'      <polyline points="{fmt_pairs(uv_xy)}" fill="none" stroke="{theme["uv"]}" '
            f'stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>'
        )

    # 数据点（只标注非零值，零值留在基线上，避免两条线在小数值处互相遮挡）
    for i, p in enumerate(points):
        if p["views"] > 0:
            add(
                f'      <circle cx="{_num(xs[i])}" cy="{_num(pv_xy[i][1])}" r="3.2" '
                f'fill="{theme["pv"]}" stroke="{theme["background"]}" stroke-width="1.5"/>'
            )
    for i, p in enumerate(points):
        if p["uniques"] > 0:
            add(
                f'      <circle cx="{_num(xs[i])}" cy="{_num(uv_xy[i][1])}" r="2.9" '
                f'fill="{theme["uv"]}" stroke="{theme["background"]}" stroke-width="1.5"/>'
            )

    # x 轴日期标签：点少时全标，点多时等距抽样
    if n <= 16:
        label_indices = list(range(n))
    else:
        slots = 8
        label_indices = sorted({round(k * (n - 1) / slots) for k in range(slots + 1)})
    for i in label_indices:
        add(
            f'      <text x="{_num(xs[i])}" y="336" text-anchor="middle" font-size="11" '
            f'fill="{theme["muted"]}">{points[i]["date"].strftime("%m-%d")}</text>'
        )

    # 标题、副标题与图例
    add(
        f'      <text x="34" y="43" font-size="23" font-weight="700" '
        f'letter-spacing="0.3" fill="{theme["title"]}">访客趋势</text>'
    )
    add(
        f'      <text x="34" y="67" font-size="12.5" fill="{theme["muted"]}">'
        f'{escape(subtitle)}</text>'
    )
    legend_y = 39.0
    legend_items = (("pv", "页面浏览", 646.0), ("uv", "独立访客", 746.0))
    for key, label, x0 in legend_items:
        color = theme[key]
        add(
            f'      <line x1="{_num(x0)}" y1="{_num(legend_y)}" x2="{_num(x0 + 20)}" '
            f'y2="{_num(legend_y)}" stroke="{color}" stroke-width="2.6" stroke-linecap="round"/>'
        )
        add(
            f'      <circle cx="{_num(x0 + 10)}" cy="{_num(legend_y)}" r="3.2" '
            f'fill="{color}" stroke="{theme["background"]}" stroke-width="1.5"/>'
        )
        add(
            f'      <text x="{_num(x0 + 28)}" y="43.5" font-size="12.5" '
            f'fill="{theme["text"]}">{escape(label)}</text>'
        )

    add(
        f'      <text x="{_num(PLOT_RIGHT)}" y="357" text-anchor="end" font-size="11" '
        f'fill="{theme["muted"]}">{escape(footer)}</text>'
    )
    add("    </g>")
    add(
        f'    <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="16" '
        f'fill="none" stroke="{theme["border"]}" stroke-width="1"/>'
    )
    add("  </g>")
    add("</svg>")
    return "\n".join(out) + "\n"


def history_document(repo: str, days: Dict[str, Dict[str, int]]) -> str:
    document = {
        "source": f"GitHub REST API: GET /repos/{repo}/traffic/views",
        "timezone": "UTC",
        "days": days,
    }
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def write_if_changed(path: Path, text: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except (OSError, UnicodeDecodeError):
            pass
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return True


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="更新访客历史并生成访客趋势折线图（SVG）")
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO,
        help="GitHub 仓库 owner/name（默认取 GITHUB_REPOSITORY 或本项目仓库）",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=f"输出目录（默认仓库内 {OUTPUT_REL.as_posix()}）",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="离线调试：读取已保存的 API JSON 响应，不发起网络请求",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    output_dir = Path(args.output_dir).resolve() if args.output_dir else ROOT / OUTPUT_REL
    history_path = output_dir / HISTORY_NAME
    try:
        if args.input:
            try:
                payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise StatsError(f"读取离线响应失败：{exc}") from None
            if not isinstance(payload, dict):
                raise StatsError("离线响应的顶层结构不是对象。")
        else:
            payload = fetch_views(args.repo, _resolve_token())
        fresh = extract_days(payload)
        existing = load_history(history_path)
        merged = merge_history(existing, fresh)
        points = build_series(merged)

        # 先在内存里生成全部产物，再统一落盘；生成失败时不会留下半套文件。
        artifacts: List[Tuple[Path, str]] = [(history_path, history_document(args.repo, merged))]
        for theme_name in ("light", "dark"):
            svg = render_svg(points, theme_name)
            artifacts.append((output_dir / f"visitor-trend-{theme_name}.svg", svg))
        for path, text in artifacts:
            changed = write_if_changed(path, text)
            print(f"{'更新' if changed else '无变化'}：{path}")
    except StatsError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"[错误] 读写统计文件失败：{exc}", file=sys.stderr)
        return 1
    print(
        f"GitHub 官方流量：本次解析 {len(fresh)} 天，累计历史 {len(merged)} 天；"
        f"折线图展示 {points[0]['date'].isoformat()} 至 {points[-1]['date'].isoformat()} 共 {len(points)} 天。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
