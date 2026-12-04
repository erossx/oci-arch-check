"""Compare an OCI image's declared platform with the ELF files it contains."""

import argparse
from dataclasses import asdict, dataclass
import json
import re
import struct
import sys

from . import __version__
from .layout import LayoutError, open_layout
from .rootfs import RootfsError, read_files


SUPPORTED_ARCHES = {"amd64", "arm64", "arm"}
ELF_MACHINES = {
    40: ("arm", 1),
    62: ("amd64", 2),
    183: ("arm64", 2),
}
ELF_HEADER_SIZES = {1: 52, 2: 64}


@dataclass
class FileResult:
    path: str
    resolved_path: str | None
    status: str
    binary_arch: str | None
    size: int | None


@dataclass
class ImageResult:
    digest: str
    platform: str
    index_platform: str | None
    config_platform: str
    status: str
    files: list[FileResult]


def image_path(value):
    if (
        not value.startswith("/")
        or any(part in {"", ".", ".."} for part in value[1:].split("/"))
        or "\\" in value
        or not value.isprintable()
    ):
        raise argparse.ArgumentTypeError(f"expected an absolute image file path, got {value!r}")
    return value


def platform_arg(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*(?:/[a-z0-9][a-z0-9_.-]*)?", value):
        raise argparse.ArgumentTypeError(f"expected os/arch or os/arch/variant, got {value!r}")
    return value


def is_selected(platform, selected):
    return not selected or any(
        platform == choice or (
            choice.count("/") == 1 and platform.startswith(choice + "/")
        )
        for choice in selected
    )


def disagree(index, config):
    if index is None:
        return False
    index_parts = index.split("/")
    config_parts = config.split("/")
    return (
        index_parts[:2] != config_parts[:2]
        or (len(index_parts) == len(config_parts) == 3 and index_parts[2] != config_parts[2])
    )


def inspect_header(header):
    if not header.startswith(b"\x7fELF"):
        return "not-elf", None
    if len(header) < 16:
        return "invalid-elf", None

    elf_class, encoding, ident_version = header[4:7]
    header_size = ELF_HEADER_SIZES.get(elf_class, 0)
    if not header_size or len(header) < header_size or encoding not in (1, 2) or ident_version != 1:
        return "invalid-elf", None

    byte_order = "<" if encoding == 1 else ">"
    _, machine, version = struct.unpack_from(byte_order + "HHI", header, 16)
    size_offset = 40 if elf_class == 1 else 52
    declared_size = struct.unpack_from(byte_order + "H", header, size_offset)[0]
    if version != 1 or declared_size != header_size:
        return "invalid-elf", None

    if machine not in ELF_MACHINES or encoding != 1:
        return "unsupported-elf", None
    architecture, expected_class = ELF_MACHINES[machine]
    if elf_class != expected_class:
        return "invalid-elf", None
    return "ok", architecture


def inspect_file(path, entry, architecture):
    status = entry.status
    binary_arch = None
    if status == "ok":
        if entry.size == 0:
            status = "empty"
        else:
            status, binary_arch = inspect_header(entry.header)
            if status == "ok" and binary_arch != architecture:
                status = "arch-mismatch"
    return FileResult(path, entry.resolved_path, status, binary_arch, entry.size)


def inspect_layout(image_path_arg, files, platform_filters):
    results = []
    with open_layout(image_path_arg) as layout:
        for image in layout.images():
            platform = image.index_platform or image.config_platform
            if not is_selected(platform, platform_filters):
                continue

            os_name, arch, *_ = platform.split("/")
            if os_name == "linux" and arch in SUPPORTED_ARCHES:
                entries = read_files(layout, image.layers, files)
                checks = [inspect_file(path, entries[path], arch) for path in files]
                status = "file-findings" if any(check.status != "ok" for check in checks) else "ok"
            else:
                checks = []
                status = "unsupported-platform"

            if disagree(image.index_platform, image.config_platform):
                status = "platform-mismatch"
            results.append(
                ImageResult(image.digest, platform, image.index_platform, image.config_platform,
                            status, checks)
            )

    if not results:
        raise LayoutError("no runnable image matches the requested platform selection")
    return results


def print_report(results, json_output):
    if json_output:
        print(json.dumps({"schema_version": 1, "images": [asdict(result) for result in results]}))
        return

    for result in results:
        print(f"{result.platform} {result.digest} {result.status}")
        if result.status == "platform-mismatch":
            print(f"  index {result.index_platform}, config {result.config_platform}")
        for check in result.files:
            destination = (
                f" -> {check.resolved_path!r}"
                if check.resolved_path and check.resolved_path != check.path else ""
            )
            architecture = f" ({check.binary_arch})" if check.binary_arch else ""
            print(f"  {check.status} {check.path!r}{destination}{architecture}")


def main():
    parser = argparse.ArgumentParser(prog="oci-arch-check", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument("--platform", action="append", default=[], type=platform_arg, metavar="OS/ARCH[/VARIANT]",
                        help="check matching platforms (repeatable)")
    parser.add_argument("image", metavar="IMAGE", help="local OCI layout directory or OCI tar archive")
    parser.add_argument("files", nargs="+", type=image_path, metavar="FILE",
                        help="absolute paths of executable files inside the image")
    args = parser.parse_intermixed_args()
    if sys.platform not in {"darwin", "linux"}:
        parser.error("this command supports macOS and Linux hosts")

    try:
        results = inspect_layout(args.image, args.files, args.platform)
    except (LayoutError, RootfsError, OSError, EOFError) as error:
        print(f"oci-arch-check: cannot inspect input: {str(error)!r}", file=sys.stderr)
        return 2

    print_report(results, args.json)
    return int(any(result.status != "ok" for result in results))


if __name__ == "__main__":
    sys.exit(main())
