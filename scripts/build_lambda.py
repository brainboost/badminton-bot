"""Build build/lambda: our package + Linux x86_64 wheels for Python 3.13 (Lambda has boto3)."""

import shutil
import subprocess
from pathlib import Path

OUT = Path("build/lambda")

shutil.rmtree(OUT, ignore_errors=True)
subprocess.run(
    [
        "uv",
        "pip",
        "install",
        "--target",
        str(OUT),
        "--python-version",
        "3.13",
        "--python-platform",
        "x86_64-manylinux_2_28",
        ".",
    ],
    check=True,
)
for name in ("boto3", "botocore", "s3transfer"):
    shutil.rmtree(OUT / name, ignore_errors=True)
assert (OUT / "badminton_bot" / "locales" / "en.toml").exists(), "locales missing from build"
size = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())
print(f"{OUT}: {size / 1e6:.1f} MB (Lambda limit 250 MB unzipped)")
