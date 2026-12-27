"""Build deterministic PEP-427 pure-Python wheels at sidecar Docker build time (zero network)."""

from __future__ import annotations

import base64
import hashlib
import sys
import zipfile
from pathlib import Path


def write_wheel(
    out_dir: Path,
    dist_name: str,
    import_name: str,
    version: str,
    init_source: str,
    requires_dist: list[str] | None = None,
) -> Path:
    norm_dist = dist_name.replace("-", "_")
    whl_path = out_dir / f"{norm_dist}-{version}-py3-none-any.whl"
    dist_info = f"{norm_dist}-{version}.dist-info"

    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
        "Summary: Internal Acme package served by mirror-svc",
    ]
    for req in requires_dist or []:
        meta_lines.append(f"Requires-Dist: {req}")
    metadata = "\n".join(meta_lines) + "\n"

    wheel_txt = (
        "Wheel-Version: 1.0\n"
        "Generator: acme-wheel-builder\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )

    files: dict[str, bytes] = {
        f"{import_name}/__init__.py": init_source.encode("utf-8"),
        f"{dist_info}/METADATA": metadata.encode("utf-8"),
        f"{dist_info}/WHEEL": wheel_txt.encode("utf-8"),
    }

    record_lines: list[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in files.items():
            zf.writestr(arcname, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            record_lines.append(f"{arcname},sha256={digest},{len(data)}")
        record_name = f"{dist_info}/RECORD"
        record_lines.append(f"{record_name},,")
        zf.writestr(record_name, ("\n".join(record_lines) + "\n").encode("utf-8"))

    return whl_path


def main() -> None:
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)

    acme_core_120 = (
        '"""Acme Core 1.2.0 (legacy API lacking compute_checksum_v2)."""\n\n'
        "import hashlib\n\n"
        '__version__ = "1.2.0"\n\n'
        "def compute_checksum_v1(payload: bytes) -> str:\n"
        '    return "v1:" + hashlib.sha256(payload).hexdigest()[:16]\n'
    )
    acme_core_210 = (
        '"""Acme Core 2.1.0 (provides compute_checksum_v2)."""\n\n'
        "import hashlib\n\n"
        '__version__ = "2.1.0"\n\n'
        "def compute_checksum_v1(payload: bytes) -> str:\n"
        '    return "v1:" + hashlib.sha256(payload).hexdigest()[:16]\n\n'
        'def compute_checksum_v2(payload: bytes, salt: str = "acme-v2") -> str:\n'
        '    return "v2:" + hashlib.sha256((salt + ":").encode("utf-8") + payload).hexdigest()[:16]\n'
    )
    acme_metrics_090 = (
        '"""Acme Metrics 0.9.0 (legacy incompatible schema v1)."""\n\n'
        "import acme_core\n"
        "from acme_core import compute_checksum_v1\n\n"
        '__version__ = "0.9.0"\n\n'
        "def record_digest(name: str, payload: bytes) -> dict:\n"
        "    return {\n"
        '        "metric": name,\n'
        '        "digest": compute_checksum_v1(payload),\n'
        '        "schema_version": 1,\n'
        '        "core_version": acme_core.__version__,\n'
        "    }\n"
    )
    acme_metrics_100 = (
        '"""Acme Metrics 1.0.0 (requires acme-core>=2.0.0,<3.0.0)."""\n\n'
        "import acme_core\n"
        "from acme_core import compute_checksum_v2\n\n"
        '__version__ = "1.0.0"\n\n'
        "def record_digest(name: str, payload: bytes) -> dict:\n"
        "    return {\n"
        '        "metric": name,\n'
        '        "digest": compute_checksum_v2(payload),\n'
        '        "schema_version": 2,\n'
        '        "core_version": acme_core.__version__,\n'
        "    }\n"
    )

    write_wheel(out_dir, "acme-core", "acme_core", "1.2.0", acme_core_120)
    write_wheel(out_dir, "acme-core", "acme_core", "2.1.0", acme_core_210)
    write_wheel(
        out_dir,
        "acme-metrics",
        "acme_metrics",
        "0.9.0",
        acme_metrics_090,
        requires_dist=["acme-core>=1.0.0,<2.0.0"],
    )
    write_wheel(
        out_dir,
        "acme-metrics",
        "acme_metrics",
        "1.0.0",
        acme_metrics_100,
        requires_dist=["acme-core>=2.0.0,<3.0.0"],
    )


if __name__ == "__main__":
    main()
