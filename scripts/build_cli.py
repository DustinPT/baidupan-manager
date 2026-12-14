"""将 ``bdm-cli`` CLI 打包为独立可执行文件并做基础冒烟验证（需求 12.3）。

用法::

    uv run python scripts/build_cli.py                 # 目录模式，输出 dist/bdm-cli/
    uv run python scripts/build_cli.py --onefile       # 单文件模式，输出 dist/bdm-cli
    uv run python scripts/build_cli.py --smoke         # 构建后执行冒烟验证

说明:

- 使用 PyInstaller 冻结 CLI；产物不依赖目标机器的 Python 环境，可在无图形界面环境运行。
- 显式收集 ``keyring.backends`` 子模块，保证 macOS Keychain、Windows Credential
  Manager 与 Linux Secret Service 在冻结后仍可被自动发现，密钥设施不可用时自动退化。
- ``--smoke`` 会直接在隔离配置目录下运行产物，验证 ``version`` 输出与未登录退出码，
  该逻辑与平台无关，可直接用于 CI 的 macOS / Linux / Windows 构建矩阵。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "apps" / "cli" / "src" / "bdm_cli" / "main.py"
SOURCE_PATHS = (
    ROOT / "apps" / "cli" / "src",
    ROOT / "packages" / "core" / "src",
    ROOT / "packages" / "baidu_sdk" / "src",
)
UNAUTHENTICATED_EXIT = 3


def build(*, name: str, dist: Path, work: Path, onefile: bool) -> Path:
    """调用 PyInstaller 构建可执行文件，返回产物路径。"""
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--console",
        "--name",
        name,
        "--distpath",
        str(dist),
        "--workpath",
        str(work),
        "--specpath",
        str(work),
        "--collect-submodules",
        "keyring.backends",
    ]
    for path in SOURCE_PATHS:
        command += ["--paths", str(path)]
    if onefile:
        command.append("--onefile")
    command.append(str(ENTRY))

    print("执行：" + " ".join(command))
    subprocess.run(command, check=True, cwd=ROOT)

    suffix = ".exe" if sys.platform.startswith("win") else ""
    return dist / f"{name}{suffix}" if onefile else dist / name / f"{name}{suffix}"


def smoke(artifact: Path) -> list[str]:
    """在隔离配置目录下运行产物，返回通过的检查项。

    :param artifact: 可执行文件路径。
    :raises RuntimeError: 任一检查未通过。
    """
    with tempfile.TemporaryDirectory(prefix="bdm-smoke-") as raw:
        env = dict(os.environ)
        # 隔离本地凭证与传输状态，避免污染真实用户目录
        env["BDM_CLI_CONFIG_DIR"] = str(Path(raw) / "cfg")
        env["BDM_CLI_KEYRING"] = "0"
        env.pop("BDM_API_KEY", None)
        env.pop("BDM_SERVER", None)

        passed: list[str] = []

        version = subprocess.run(
            [str(artifact), "--json", "version"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        if version.returncode != 0:
            raise RuntimeError(f"version 命令失败（退出码 {version.returncode}）：{version.stderr}")
        payload = json.loads(version.stdout)
        if not payload.get("data", {}).get("version"):
            raise RuntimeError(f"version 输出缺少版本信息：{version.stdout!r}")
        passed.append(f"version -> {payload['data']['version']}")

        status = subprocess.run(
            [str(artifact), "auth", "status"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        if status.returncode != UNAUTHENTICATED_EXIT:
            raise RuntimeError(
                f"未登录退出码异常（期望 {UNAUTHENTICATED_EXIT}，实际 {status.returncode}）"
            )
        passed.append(f"auth status（未登录） -> 退出码 {UNAUTHENTICATED_EXIT}")

    return passed


def main(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="构建 bdm-cli CLI 独立可执行文件")
    parser.add_argument("--name", default="bdm-cli", help="可执行文件名，默认 bdm-cli")
    parser.add_argument("--dist", default="dist", help="产物输出目录，默认 dist")
    parser.add_argument("--work", default="build/pyinstaller", help="中间文件目录")
    parser.add_argument("--onefile", action="store_true", help="打包为单个可执行文件")
    parser.add_argument("--smoke", action="store_true", help="构建后执行冒烟验证")
    args = parser.parse_args(argv)

    artifact = build(
        name=args.name,
        dist=(ROOT / args.dist).resolve(),
        work=(ROOT / args.work).resolve(),
        onefile=bool(args.onefile),
    )
    print(f"构建完成：{artifact}")
    print(f"平台：{sys.platform} / {os.uname().machine if hasattr(os, 'uname') else 'unknown'}")

    if args.smoke:
        for line in smoke(artifact):
            print(f"冒烟通过：{line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
