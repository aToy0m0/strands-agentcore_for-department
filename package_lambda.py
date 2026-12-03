"""Build the common Lambda ZIP without contacting AWS."""
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
MODULES = ("__init__", "contracts", "handlers", "jobs", "log_retention", "proof", "tools")


def main():
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / "lambda.zip"
    with ZipFile(path, "w") as archive:
        for name in (*(f"app/{module}.py" for module in MODULES), "response_stream.js"):
            info = ZipInfo(name)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            content = (ROOT / name).read_bytes().replace(b"\r\n", b"\n")
            archive.writestr(info, content)
    print(f"{path.relative_to(ROOT)} sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
