"""Build the common Lambda ZIP without contacting AWS."""
import hashlib
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
MODULES = ("__init__", "contracts", "handlers", "jobs", "log_retention", "proof", "tools")


def main():
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / "lambda.zip"
    # The bridge is bundled with its AG-UI SDK dependencies. The Lambda runtime provides the AWS SDK.
    bridge = subprocess.run(["node", str(ROOT / "scripts" / "build-bridge.cjs")], check=True,
                            capture_output=True, text=True).stdout.strip()
    sources = {f"app/{module}.py": ROOT / "app" / f"{module}.py" for module in MODULES}
    sources["response_stream.js"] = Path(bridge)
    with ZipFile(path, "w") as archive:
        for name, source in sources.items():
            info = ZipInfo(name)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, source.read_bytes().replace(b"\r\n", b"\n"))
    print(f"{path.relative_to(ROOT)} sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
