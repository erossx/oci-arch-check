"""Black-box CLI tests with self-contained, spec-shaped OCI image fixtures.

Run from the repository root: python3 -B -m unittest discover -s tests -v
No Docker daemon, network access, or third-party Python packages are required.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar"


def elf(machine: int, bits: int = 64) -> bytes:
    """Build a little-endian ELF header and one executable PT_LOAD segment.

    These are architecture-inspection fixtures, not claimed executable programs.
    Header and program-header offsets/sizes are structurally realistic.
    """
    ident = b"\x7fELF" + bytes((2 if bits == 64 else 1, 1, 1, 0, 0)) + b"\0" * 7
    if bits == 64:
        header = struct.pack("<HHIQQQIHHHHHH", 2, machine, 1, 0x400078,
                             64, 0, 0, 64, 56, 1, 0, 0, 0)
        program = struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000,
                              124, 124, 0x1000)
    else:
        header = struct.pack("<HHIIIIIHHHHHH", 2, machine, 1, 0x10054,
                             52, 0, 0x05000000 if machine == 40 else 0,
                             52, 32, 1, 0, 0, 0)
        program = struct.pack("<IIIIIIII", 1, 0, 0x10000, 0x10000,
                              88, 88, 5, 0x1000)
    return ident + header + program + b"\0\0\0\0"


AMD64 = elf(62)
ARM64 = elf(183)
ARMV7 = elf(40, 32)


def layer(entries: list[tuple]) -> bytes:
    """Entries are (path, bytes), or (path, kind, target) for links/dirs."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for entry in entries:
            info = tarfile.TarInfo(entry[0])
            info.mtime = 0
            info.mode = 0o755
            if isinstance(entry[1], bytes):
                info.size = len(entry[1])
                archive.addfile(info, io.BytesIO(entry[1]))
            else:
                kind, target = entry[1:]
                info.type = {"symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
                             "dir": tarfile.DIRTYPE}[kind]
                info.linkname = target
                archive.addfile(info)
    return stream.getvalue()


class Layout:
    def __init__(self, root: Path):
        self.root = root
        (root / "blobs" / "sha256").mkdir(parents=True)
        (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
        self.manifests = []

    def blob(self, content: bytes, media_type: str) -> dict:
        digest = hashlib.sha256(content).hexdigest()
        (self.root / "blobs" / "sha256" / digest).write_bytes(content)
        return {"mediaType": media_type, "digest": "sha256:" + digest, "size": len(content)}

    def json_blob(self, content: dict, media_type: str) -> dict:
        return self.blob(json.dumps(content, separators=(",", ":")).encode(), media_type)

    def image(self, architecture: str, layers: list[bytes], *, variant: str | None = None,
              index_architecture: str | None = None) -> dict:
        platform = {"os": "linux", "architecture": architecture}
        if variant:
            platform["variant"] = variant
        config = dict(platform)
        config.update({"config": {}, "rootfs": {"type": "layers", "diff_ids": [
            "sha256:" + hashlib.sha256(data).hexdigest() for data in layers]}})
        config_desc = self.json_blob(config, OCI_CONFIG)
        layer_descs = [self.blob(data, OCI_LAYER) for data in layers]
        manifest = {"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                    "config": config_desc, "layers": layer_descs}
        desc = self.json_blob(manifest, OCI_MANIFEST)
        desc["platform"] = dict(platform)
        if index_architecture:
            desc["platform"]["architecture"] = index_architecture
        self.manifests.append(desc)
        self.finish()
        return {"descriptor": desc, "config": config_desc, "layers": layer_descs,
                "manifest": manifest}

    def finish(self):
        (self.root / "index.json").write_text(json.dumps({
            "schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": self.manifests}), encoding="utf-8")

    def archive(self, destination: Path):
        with tarfile.open(destination, "w") as archive:
            for item in sorted(self.root.rglob("*")):
                archive.add(item, arcname=str(item.relative_to(self.root)), recursive=False)


class CLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="oci-arch-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.layout = Layout(self.base / "layout")

    def run_cli(self, *paths: str, image: Path | None = None,
                platform: str | None = None, expected: int = 0) -> dict:
        command = [sys.executable, "-B", "-m", "oci_arch_check", "--json"]
        if platform:
            command.extend(["--platform", platform])
        command.append(str(image or self.layout.root))
        command.extend(paths)
        result = subprocess.run(command, cwd=REPO, capture_output=True, text=True,
                                timeout=20, check=False)
        details = f"command={command!r}\nstdout={result.stdout}\nstderr={result.stderr}"
        self.assertEqual(result.returncode, expected, details)
        if expected == 2:
            return {}
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail("CLI stdout is not one JSON document:\n" + details)
        self.assertEqual(report["schema_version"], 1)
        self.assertIsInstance(report["images"], list)
        for item in report["images"]:
            self.assertRegex(item["digest"], r"^sha256:[0-9a-f]{64}$")
            self.assertIsInstance(item["config_platform"], str)
            self.assertTrue(item["index_platform"] is None or isinstance(item["index_platform"], str))
            self.assertIn("platform", item)
            for finding in item["files"]:
                self.assertIn("path", finding)
                self.assertTrue(finding["resolved_path"] is None or isinstance(finding["resolved_path"], str))
                self.assertTrue(finding["binary_arch"] is None or isinstance(finding["binary_arch"], str))
                self.assertTrue(finding["size"] is None or isinstance(finding["size"], int))
        return report

    def test_all_platforms_are_reported_in_index_order(self):
        a = self.layout.image("arm64", [layer([("bin/tool", ARM64)])])
        b = self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        report = self.run_cli("/bin/tool")
        self.assertEqual([item["digest"] for item in report["images"]],
                         [a["descriptor"]["digest"], b["descriptor"]["digest"]])
        self.assertEqual([item["config_platform"] for item in report["images"]],
                         ["linux/arm64", "linux/amd64"])
        for item in report["images"]:
            self.assertEqual(item["status"], "ok")
            self.assertEqual(item["files"][0]["status"], "ok")

    def test_platform_filter_and_empty_selection(self):
        self.layout.image("arm64", [layer([("bin/tool", ARM64)])])
        self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        report = self.run_cli("/bin/tool", platform="linux/amd64")
        self.assertEqual(len(report["images"]), 1)
        self.assertEqual(report["images"][0]["config_platform"], "linux/amd64")
        self.run_cli("/bin/tool", platform="linux/ppc64le", expected=2)

    def test_armv7_symlink_to_aarch64_is_a_finding(self):
        self.layout.image("arm", [layer([("usr/libexec/tool", ARM64),
                          ("bin/tool", "symlink", "../usr/libexec/tool")])], variant="v7")
        item = self.run_cli("/bin/tool", expected=1)["images"][0]
        self.assertEqual(item["status"], "file-findings")
        finding = item["files"][0]
        self.assertEqual(finding["path"], "/bin/tool")
        self.assertEqual(finding["resolved_path"], "/usr/libexec/tool")
        self.assertEqual(finding["status"], "arch-mismatch")
        self.assertEqual(finding["binary_arch"], "arm64")
        self.assertEqual(finding["size"], len(ARM64))

    def test_valid_armv7_header(self):
        self.layout.image("arm", [layer([("bin/tool", ARMV7)])], variant="v7")
        self.assertEqual(self.run_cli("/bin/tool")["images"][0]["files"][0]["status"], "ok")

    def test_index_config_platform_disagreement(self):
        self.layout.image("amd64", [layer([("bin/tool", AMD64)])], index_architecture="arm64")
        item = self.run_cli("/bin/tool", expected=1)["images"][0]
        self.assertEqual(item["status"], "platform-mismatch")
        self.assertEqual(item["index_platform"], "linux/arm64")
        self.assertEqual(item["config_platform"], "linux/amd64")

    def test_config_platform_is_used_when_descriptor_has_no_platform(self):
        self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        del self.layout.manifests[0]["platform"]
        self.layout.finish()
        item = self.run_cli("/bin/tool")["images"][0]
        self.assertIsNone(item["index_platform"])
        self.assertEqual(item["config_platform"], "linux/amd64")
        self.assertEqual(item["platform"], "linux/amd64")
        self.assertEqual(item["status"], "ok")

    def test_unsupported_platform_is_reported_as_a_finding(self):
        self.layout.image("ppc64le", [layer([("bin/tool", AMD64)])])
        item = self.run_cli("/bin/tool", expected=1)["images"][0]
        self.assertEqual(item["status"], "unsupported-platform")
        self.assertEqual(item["config_platform"], "linux/ppc64le")

    def test_empty_file_is_distinct_from_architecture_mismatch(self):
        self.layout.image("amd64", [layer([("bin/tool", b"")])])
        item = self.run_cli("/bin/tool", expected=1)["images"][0]
        self.assertEqual(item["status"], "file-findings")
        self.assertEqual(item["files"][0]["status"], "empty")
        self.assertEqual(item["files"][0]["size"], 0)
        self.assertIsNone(item["files"][0]["binary_arch"])

    def test_non_elf_truncated_elf_and_unknown_machine(self):
        self.layout.image("amd64", [layer([
            ("bin/text", b"#!/bin/sh\nexit 0\n"),
            ("bin/truncated", b"\x7fELF\x02\x01\x01"),
            ("bin/unknown", elf(0xffff)),
        ])])
        files = self.run_cli("/bin/text", "/bin/truncated", "/bin/unknown", expected=1)["images"][0]["files"]
        self.assertEqual([item["status"] for item in files], ["not-elf", "invalid-elf", "unsupported-elf"])

    def test_missing_directory_and_cyclic_links(self):
        self.layout.image("amd64", [layer([
            ("bin", "dir", ""), ("bin/a", "symlink", "b"),
            ("bin/b", "symlink", "a"), ("bin/dangling", "symlink", "absent"),
        ])])
        files = self.run_cli("/missing", "/bin", "/bin/a", "/bin/dangling", expected=1)["images"][0]["files"]
        self.assertEqual([item["status"] for item in files],
                         ["missing", "not-regular", "unresolved-link", "unresolved-link"])

    def test_layer_replacement_symlink_chain_and_hardlink(self):
        self.layout.image("amd64", [
            layer([("usr/libexec/tool", ARM64)]),
            layer([("usr/libexec/tool", AMD64),
                   ("usr/bin/middle", "symlink", "../libexec/tool"),
                   ("bin/tool", "symlink", "/usr/bin/middle"),
                   ("bin/copy", "hardlink", "usr/libexec/tool")]),
        ])
        files = self.run_cli("/bin/tool", "/bin/copy")["images"][0]["files"]
        self.assertEqual([item["status"] for item in files], ["ok", "ok"])
        self.assertEqual(files[0]["resolved_path"], "/usr/libexec/tool")
        self.assertEqual([item["size"] for item in files], [len(AMD64), len(AMD64)])

    def test_whiteout_and_opaque_directory_apply_to_lower_layers(self):
        self.layout.image("amd64", [
            layer([("bin/deleted", AMD64), ("opt/old", AMD64), ("opt/replaced", ARM64)]),
            layer([("bin/.wh.deleted", b""), ("opt/new", AMD64),
                   ("opt/.wh..wh..opq", b""), ("opt/replaced", AMD64)]),
        ])
        files = self.run_cli("/bin/deleted", "/opt/old", "/opt/new", "/opt/replaced", expected=1)["images"][0]["files"]
        self.assertEqual([item["status"] for item in files], ["missing", "missing", "ok", "ok"])

    def test_archive_round_trip_matches_directory(self):
        self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        before = self.run_cli("/bin/tool")
        archive = self.base / "image.tar"
        self.layout.archive(archive)
        self.assertEqual(self.run_cli("/bin/tool", image=archive), before)

    def test_corrupt_manifest_descriptor_size_is_rejected(self):
        self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        self.layout.manifests[0]["size"] += 1
        self.layout.finish()
        self.run_cli("/bin/tool", expected=2)

    def test_corrupt_config_digest_is_rejected(self):
        image = self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        digest = image["config"]["digest"].split(":", 1)[1]
        path = self.layout.root / "blobs" / "sha256" / digest
        content = path.read_bytes()
        # Same byte count and valid JSON, but bytes no longer match the descriptor.
        path.write_bytes(content.replace(b"amd64", b"arm64"))
        self.run_cli("/bin/tool", expected=2)

    def test_corrupt_layer_digest_is_rejected(self):
        image = self.layout.image("amd64", [layer([("bin/tool", AMD64)])])
        digest = image["layers"][0]["digest"].split(":", 1)[1]
        path = self.layout.root / "blobs" / "sha256" / digest
        content = bytearray(path.read_bytes())
        content[512 + 120] ^= 1
        path.write_bytes(content)
        self.run_cli("/bin/tool", expected=2)


if __name__ == "__main__":
    unittest.main()
