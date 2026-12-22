#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# ///
"""批量更新工作区版本号并补齐更新日志骨架。"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

SEMVER_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
ROOT = Path(__file__).resolve().parents[1]


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        description="同步更新项目内所有发布版本号，并在 CHANGELOG 中插入新版本占位。"
    )
    parser.add_argument(
        "target_version",
        nargs="?",
        help="目标语义化版本号，例如 0.3.0；未提供时按 --part 自动递增。",
    )
    parser.add_argument(
        "--part",
        choices=("patch", "minor", "major"),
        default="patch",
        help="未显式提供目标版本时，按该级别自动递增，默认 patch。",
    )
    parser.add_argument(
        "--date",
        dest="release_date",
        default=date.today().isoformat(),
        help="写入 CHANGELOG 的发布日期，默认今天，格式 YYYY-MM-DD。",
    )
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="只更新文本文件，不执行 uv lock。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要发生的变更，不落盘。",
    )
    return parser.parse_args()


def read_text(path: Path) -> str:
    """读取 UTF-8 文本文件。"""
    return path.read_text(encoding="utf-8")


def write_text(path: Path, content: str) -> None:
    """写入 UTF-8 文本文件。"""
    path.write_text(content, encoding="utf-8")


def ensure_semver(value: str) -> tuple[int, int, int]:
    """校验并解析语义化版本号。"""
    match = SEMVER_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(f"版本号必须是 x.y.z 形式：{value}")
    return tuple(int(part) for part in match.groups())


def bump_version(current: str, part: str) -> str:
    """按指定级别递增版本。"""
    major, minor, patch = ensure_semver(current)
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def replace_exact(text: str, old: str, new: str, path: Path) -> str:
    """执行一次且仅一次精确替换，避免静默漏改。"""
    count = text.count(old)
    if count != 1:
        raise ValueError(f"{path} 中预期只出现一次 {old!r}，实际为 {count} 次。")
    return text.replace(old, new, 1)


def update_release_files(current_version: str, next_version: str, dry_run: bool) -> list[Path]:
    """同步更新各包版本号与相互依赖约束。"""
    replacements = {
        ROOT / "pyproject.toml": [
            (f'version = "{current_version}"', f'version = "{next_version}"'),
        ],
        ROOT / "apps/web/pyproject.toml": [
            (f'version = "{current_version}"', f'version = "{next_version}"'),
            (f'"bdm-core=={current_version}"', f'"bdm-core=={next_version}"'),
            (f'"bdm-baidu=={current_version}"', f'"bdm-baidu=={next_version}"'),
        ],
        ROOT / "apps/cli/pyproject.toml": [
            (f'version = "{current_version}"', f'version = "{next_version}"'),
            (f'"bdm-core=={current_version}"', f'"bdm-core=={next_version}"'),
            (f'"bdm-baidu=={current_version}"', f'"bdm-baidu=={next_version}"'),
        ],
        ROOT / "packages/core/pyproject.toml": [
            (f'version = "{current_version}"', f'version = "{next_version}"'),
        ],
        ROOT / "packages/baidu_sdk/pyproject.toml": [
            (f'version = "{current_version}"', f'version = "{next_version}"'),
            (f'"bdm-core=={current_version}"', f'"bdm-core=={next_version}"'),
        ],
    }

    changed_files: list[Path] = []
    for path, items in replacements.items():
        content = read_text(path)
        updated = content
        for old, new in items:
            updated = replace_exact(updated, old, new, path)
        if updated != content:
            changed_files.append(path)
            if not dry_run:
                write_text(path, updated)
    return changed_files


def update_changelog(next_version: str, release_date: str, dry_run: bool) -> Path | None:
    """在 CHANGELOG 头部插入新版本占位段落。"""
    path = ROOT / "CHANGELOG.md"
    content = read_text(path)
    if f"## [{next_version}]" in content:
        raise ValueError(f"CHANGELOG 已存在 {next_version} 条目。")

    marker = "## [Unreleased]\n"
    if marker not in content:
        raise ValueError("CHANGELOG 缺少 `## [Unreleased]` 标记，无法自动插入新版本条目。")

    insertion = (
        "## [Unreleased]\n\n"
        f"## [{next_version}] - {release_date}\n\n"
        "### 变更\n\n"
        "- 待补充\n"
    )
    updated = content.replace(marker, insertion, 1)
    if updated == content:
        return None
    if not dry_run:
        write_text(path, updated)
    return path


def run_uv_lock() -> None:
    """刷新 uv.lock，确保工作区版本和锁文件一致。"""
    subprocess.run(["uv", "lock"], cwd=ROOT, check=True)


def current_version() -> str:
    """读取根 pyproject 中的当前版本。"""
    content = read_text(ROOT / "pyproject.toml")
    match = re.search(r'^version = "([^"]+)"$', content, re.MULTILINE)
    if match is None:
        raise ValueError("无法从根 pyproject.toml 读取当前版本号。")
    return match.group(1)


def resolve_next_version(args: argparse.Namespace, current: str) -> str:
    """计算目标版本号。"""
    if args.target_version:
        ensure_semver(args.target_version)
        return args.target_version
    return bump_version(current, args.part)


def print_summary(
    current: str, next_version: str, changed_files: list[Path], dry_run: bool
) -> None:
    """输出本次变更摘要。"""
    mode = "预演" if dry_run else "完成"
    print(f"{mode}版本升级：{current} -> {next_version}")
    for path in changed_files:
        print(f"  - {path.relative_to(ROOT)}")
    if not dry_run:
        print("\n后续建议：")
        print("  1. 补全 CHANGELOG 中的“待补充”内容")
        print("  2. 运行质量检查与测试")
        print("  3. 提交、打 tag 并推送")


def main() -> int:
    """脚本入口。"""
    args = parse_args()
    try:
        current = current_version()
        next_version = resolve_next_version(args, current)
        if next_version == current:
            raise ValueError("目标版本与当前版本相同，无需重复升级。")

        changed_files = update_release_files(current, next_version, args.dry_run)
        changelog_path = update_changelog(next_version, args.release_date, args.dry_run)
        if changelog_path is not None:
            changed_files.append(changelog_path)

        if not args.no_lock and not args.dry_run:
            run_uv_lock()
            changed_files.append(ROOT / "uv.lock")

        print_summary(current, next_version, changed_files, args.dry_run)
        return 0
    except (subprocess.CalledProcessError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
