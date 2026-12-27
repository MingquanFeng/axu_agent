from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


DESKTOP_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = DESKTOP_DIR.parent
BUILD_DIR = DESKTOP_DIR / "build" / "pyinstaller"
OUTPUT_DIR = BUILD_DIR / "dist"
TARGET_DIR = DESKTOP_DIR / "src-tauri" / "runtime-dist"
LEGACY_BINARIES_DIR = DESKTOP_DIR / "src-tauri" / "binaries"
ENTRY_POINT = DESKTOP_DIR / "runtime_sidecar.py"
EXCLUDED_MODULES: tuple[str, ...] = (
    "torch", "torchvision", "torchaudio",
    "cv2", "transformers", "tokenizers", "huggingface_hub", "hf_xet",
    "safetensors", "accelerate",
    "scipy", "numpy", "pandas", "matplotlib", "PIL",
    "sympy", "mpmath", "networkx", "sqlalchemy",
    "pytest", "_pytest",
    "xlsxwriter",
    "IPython", "jupyter", "notebook",
    "tkinter", "PyQt5", "PyQt6", "PySide6",
)


SUPPORTED_TARGETS: frozenset[str] = frozenset({
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
})


def fail(message: str) -> None:
    raise SystemExit(f"桌面运行时打包失败：{message}")


def find_python() -> Path:
    configured = os.environ.get("AUTOMATION_AGENT_PYTHON", "").strip()
    if configured:
        python = Path(configured).expanduser()
    else:
        if sys.platform == "win32":
            venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        else:
            venv_python = PROJECT_ROOT / ".venv" / "bin" / "python"
        python = venv_python if venv_python.is_file() else Path(sys.executable)
    if not python.is_file():
        fail(f"Python 解释器不存在：{python}")
    # Keep venv interpreter symlinks intact: resolve() follows a venv's Python
    # symlink and would bypass that venv's site-packages.
    return python.absolute()


def find_rustc() -> str:
    rustc = shutil.which("rustc")
    if rustc:
        return rustc
    candidate = Path.home() / ".cargo" / "bin" / "rustc"
    if candidate.is_file():
        return str(candidate)
    fail("找不到 rustc；请安装 Rust stable 工具链。")


def build_pyinstaller_args(python: Path) -> list[str]:
    """生成目录模式 sidecar 的 PyInstaller 构建参数，避免每次启动单文件自解压耗时。"""
    args = [
        str(python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--contents-directory",
        "_internal",
        "--name",
        "axu-agent-runtime",
        "--paths",
        str(PROJECT_ROOT),
        # 内置 Skill 是按需读取的文本资源；PyInstaller 不会仅凭 Python import 收集。
        "--add-data",
        f"{PROJECT_ROOT / 'agent' / 'skills'}{os.pathsep}agent/skills",
        # jsonschema 的 URL 格式校验依赖 rfc3987_syntax 的 Lark 语法文件。
        "--collect-data",
        "rfc3987_syntax",
        "--collect-data",
        "tree_sitter_language_pack",
        # python-docx 依赖内置 templates/default.docx 资源文件。
        "--collect-data",
        "docx",
        "--hidden-import",
        "openpyxl",
        "--hidden-import",
        "openpyxl.styles",
        "--hidden-import",
        "openpyxl.utils",
        "--hidden-import",
        "tree_sitter",
        "--hidden-import",
        "tree_sitter_language_pack",
        "--hidden-import",
        "langchain_deepseek",
        "--hidden-import",
        "langchain_openai",
        "--copy-metadata",
        "langchain-deepseek",
        "--copy-metadata",
        "langchain-openai",
        "--distpath",
        str(OUTPUT_DIR),
        "--workpath",
        str(BUILD_DIR / "work"),
        "--specpath",
        str(BUILD_DIR / "spec"),
    ]
    for module in EXCLUDED_MODULES:
        args.extend(["--exclude-module", module])
    args.append(str(ENTRY_POINT))
    return args


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    python = find_python()
    check = subprocess.run(
        [
            str(python),
            "-c",
            "import fastapi, uvicorn, langchain_deepseek, langchain_openai, docx, openpyxl",
        ],
        capture_output=True,
        text=True,
    )
    if check.returncode:
        fail(
            "所选 Python 环境缺少项目运行依赖。请使用已安装项目依赖的解释器，"
            "并先安装 desktop/requirements-build.txt。\n"
            f"{check.stderr.strip()}"
        )

    pyinstaller_check = subprocess.run(
        [str(python), "-m", "PyInstaller", "--version"],
        capture_output=True,
        text=True,
    )
    if pyinstaller_check.returncode:
        fail(
            "所选 Python 环境尚未安装 PyInstaller；请执行 "
            f"\"{python}\" -m pip install -r desktop/requirements-build.txt。"
        )

    target = subprocess.check_output(
        [find_rustc(), "--print", "host-tuple"], text=True
    ).strip()
    if target not in SUPPORTED_TARGETS:
        fail(f"暂不支持当前 Rust 构建目标：{target}")

    exe_suffix = ".exe" if "windows" in target else ""
    output_dir = OUTPUT_DIR / "axu-agent-runtime"
    output_binary = output_dir / f"axu-agent-runtime{exe_suffix}"
    subprocess.run(build_pyinstaller_args(python), cwd=PROJECT_ROOT, check=True)
    if not output_binary.is_file():
        fail(f"未找到 PyInstaller 生成的可执行文件：{output_binary}")

    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = TARGET_DIR / "axu-agent-runtime"
    if target_dir.exists():
        shutil.rmtree(target_dir)
    shutil.copytree(output_dir, target_dir, symlinks=True)
    target_binary = target_dir / f"axu-agent-runtime{exe_suffix}"
    if os.name == "posix":
        target_binary.chmod(0o755)
    legacy_binary = LEGACY_BINARIES_DIR / f"axu-agent-runtime-{target}{exe_suffix}"
    if legacy_binary.exists():
        legacy_binary.unlink()
    print(f"已生成 Tauri 目录模式 runtime：{target_dir}")


if __name__ == "__main__":
    main()
