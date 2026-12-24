"""Install the skill's dependencies outside the Git checkout. No global pip changes."""

import argparse
import hashlib
import subprocess
import sys
import venv
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
SPEC = BASE / "runtime/requirements.txt"
PINS = BASE / "constraints-py312.txt"


def main():
    if sys.version_info < (3, 11):
        raise SystemExit("需要 Python 3.11 或更高，优先使用 Python 3.12")
    key = hashlib.sha256(SPEC.read_bytes() + PINS.read_bytes()).hexdigest()[:12]
    default = (
        Path.home() / ".cache" / "studio-lab" / f"py{sys.version_info.major}{sys.version_info.minor}-{key}"
    )
    p = argparse.ArgumentParser(description="安装 Studio Lab 独立环境并自检")
    p.add_argument("--venv", type=Path, default=default)
    p.add_argument("--python-path", action="store_true")
    p.add_argument("--wheelhouse", type=Path, help="只从给定目录的已授权 wheel 安装，不联网")
    a = p.parse_args()
    dest = a.venv.resolve()
    python = dest / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if a.python_path:
        print(python)
        return
    if dest.is_relative_to(BASE):
        raise SystemExit("请选择 Skill 外部的独立环境目录")
    if not python.is_file():
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            raise SystemExit("环境目录不是空目录")
        venv.EnvBuilder(with_pip=True).create(dest)
    if not (dest / "pyvenv.cfg").is_file():
        raise SystemExit("目标不是独立虚拟环境")

    def call(*args):
        subprocess.run([str(python), "-I", "-B", "-X", "utf8", *args], check=True)

    flags = ["-m", "pip", "install", "--only-binary=:all:", "--disable-pip-version-check", "-r", str(SPEC)]
    if sys.version_info[:2] == (3, 12):
        flags += ["-c", str(PINS)]
    if a.wheelhouse:
        flags += ["--no-index", "--find-links", str(a.wheelhouse.resolve())]
    call(*flags)
    call("-m", "pip", "check")
    call(str(BASE / "scripts/doctor.py"))
    print("Python", python)


if __name__ == "__main__":
    main()
