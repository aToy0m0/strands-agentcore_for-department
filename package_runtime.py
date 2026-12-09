"""Build the Python ARM64 AgentCore Runtime ZIP locally."""
import hashlib
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

RUNTIME_PYTHON = (3, 14)
ROOT = Path(__file__).resolve().parent
MODULES = ("__init__", "budget", "call_limits", "contracts", "history", "proof", "runtime", "server", "strands_runtime", "telemetry")


def add_file(archive, name, content):
    info = ZipInfo(name)
    info.create_system = 3
    info.compress_type = ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, content)


def main():
    python_version = ".".join(map(str, RUNTIME_PYTHON))
    abi = "cp{}".format("".join(map(str, RUNTIME_PYTHON)))
    if sys.version_info[:2] != RUNTIME_PYTHON:
        raise SystemExit(f"Use Python {python_version} to package the AgentCore Runtime.")
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / "runtime.zip"
    with TemporaryDirectory(dir=out) as tmp:
        wheels = Path(tmp) / "wheels"
        platforms = ["manylinux2014_aarch64", *(f"manylinux_2_{minor}_aarch64" for minor in range(34, 16, -1))]
        subprocess.run([
            sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-deps",
            "--no-compile", "--only-binary=:all:",
            *(arg for platform in platforms for arg in ("--platform", platform)),
            "--implementation", "cp", "--python-version", python_version, "--abi", abi,
            "--target", str(wheels), "-r", str(ROOT / "requirements-runtime.lock"),
        ], check=True)
        packaged = Path(tmp) / "runtime.zip"
        with ZipFile(packaged, "w") as archive:
            for file in sorted(p for p in wheels.rglob("*") if p.is_file()):
                name = file.relative_to(wheels).as_posix()
                if name.endswith("/direct_url.json"):
                    raise ValueError("Runtime dependencies must be registry wheels")
                add_file(archive, name, file.read_bytes())
            for name in ("runtime_main.py", *(f"app/{module}.py" for module in MODULES)):
                add_file(archive, name, (ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
            for file in sorted((ROOT / "agents").glob("*.py")):
                add_file(archive, file.relative_to(ROOT).as_posix(), file.read_bytes().replace(b"\r\n", b"\n"))
        packaged.replace(path)
    print(f"{path.relative_to(ROOT)} sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
