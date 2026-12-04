"""Read local OCI layouts without extracting or executing their contents."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tarfile
from typing import BinaryIO, Iterator


class LayoutError(ValueError):
    """Invalid, unsupported, or unsafe OCI input."""


_IMAGE_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
_INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
_CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
_ATTESTATION_TYPES = {
    "application/vnd.in-toto+json",
    "application/vnd.dsse.envelope.v1+json",
}
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})\Z")
_PLATFORM_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_MAX_JSON = 16 * 1024 * 1024
_MAX_NODES = 4096
_MAX_DEPTH = 64
_MAX_ARCHIVE_ENTRIES = 200_000


@dataclass(frozen=True)
class Image:
    digest: str
    index_platform: str | None
    config_platform: str
    layers: tuple[dict, ...]


def _descriptor(value: object) -> tuple[str, int]:
    if not isinstance(value, dict):
        raise LayoutError("Invalid OCI descriptor")
    digest, size = value.get("digest"), value.get("size")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise LayoutError("Blob digest must be a lowercase sha256 digest")
    if type(size) is not int or size < 0:
        raise LayoutError("Invalid blob size")
    return digest, size


def _platform(value: object, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, dict):
        raise LayoutError("Invalid image platform")
    parts = [value.get("os"), value.get("architecture")]
    variant = value.get("variant")
    if variant is not None and variant != "":
        parts.append(variant)
    if any(not isinstance(p, str) or not _PLATFORM_PART.fullmatch(p) for p in parts):
        raise LayoutError("Image platform requires valid os and architecture")
    return "/".join(parts)


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise LayoutError("Duplicate key in OCI JSON")
        result[key] = value
    return result


def _parse_json(data: bytes) -> dict:
    try:
        value = json.loads(data, object_pairs_hook=_json_object)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise LayoutError("Invalid OCI JSON") from exc
    if not isinstance(value, dict):
        raise LayoutError("OCI JSON must be an object")
    return value


def _open_host_path(path: str | Path) -> int:
    """Resolve the selected outer path, then open its canonical components."""
    parts = Path(path).resolve(strict=True).parts
    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY)
    try:
        for position, part in enumerate(parts[1:]):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if position < len(parts) - 2:
                flags |= os.O_DIRECTORY
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


class _VerifyingReader:
    def __init__(self, raw: BinaryIO, digest: str, size: int):
        self.raw = raw
        self.digest = digest
        self.expected_size = size
        self.count = 0
        self.hasher = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(size)
        self.count += len(data)
        self.hasher.update(data)
        if self.count > self.expected_size:
            raise LayoutError(f"Blob size mismatch: {self.digest}")
        return data

    def finish(self) -> None:
        while self.read(1024 * 1024):
            pass
        if self.count != self.expected_size:
            raise LayoutError(f"Blob size mismatch: {self.digest}")
        if self.hasher.hexdigest() != self.digest.split(":", 1)[1]:
            raise LayoutError(f"Blob digest mismatch: {self.digest}")


class Layout:
    def __init__(self, *, directory_fd: int | None = None, archive: tarfile.TarFile | None = None):
        self._directory_fd = directory_fd
        self._archive = archive
        self._members: dict[str, tarfile.TarInfo] = {}
        if archive is not None:
            self._index_archive()
        marker = self._read_json("oci-layout", limit=65536)
        if marker.get("imageLayoutVersion") != "1.0.0":
            raise LayoutError("Unsupported OCI image layout version (expected 1.0.0)")
        self._index = self._read_json("index.json")
        self._validate_index(self._index)

    def _index_archive(self) -> None:
        assert self._archive is not None
        seen: set[str] = set()
        for number, member in enumerate(self._archive):
            if number >= _MAX_ARCHIVE_ENTRIES:
                raise LayoutError("OCI archive contains too many entries")
            name = member.name
            if name.startswith("/") or "\\" in name or "\x00" in name:
                raise LayoutError("Unsafe OCI archive member path")
            parts = name.split("/")
            if ".." in parts:
                raise LayoutError("Unsafe OCI archive member path")
            canonical = "/".join(p for p in parts if p not in ("", "."))
            relevant = canonical in ("oci-layout", "index.json", "blobs") or canonical.startswith("blobs/")
            if not relevant:
                continue
            if canonical in seen:
                raise LayoutError(f"Duplicate OCI archive member: {canonical}")
            seen.add(canonical)
            is_blob_directory = canonical == "blobs" or (canonical.startswith("blobs/") and canonical.count("/") == 1)
            if is_blob_directory:
                if not member.isdir():
                    raise LayoutError(f"OCI archive directory is not a directory: {canonical}")
                continue
            if not member.isfile() or member.sparse is not None:
                raise LayoutError(f"OCI archive member is not a regular file: {canonical}")
            self._members[canonical] = member

    @contextmanager
    def _open_member(self, name: str) -> Iterator[BinaryIO]:
        try:
            if self._archive is not None:
                member = self._members.get(name)
                if member is None:
                    raise LayoutError(f"Missing OCI member: {name}")
                raw = self._archive.extractfile(member)
                if raw is None:
                    raise LayoutError(f"Cannot read OCI member: {name}")
                with raw:
                    yield raw
                return
            assert self._directory_fd is not None
            fd = os.dup(self._directory_fd)
            try:
                parts = name.split("/")
                for position, part in enumerate(parts):
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    if position < len(parts) - 1:
                        flags |= os.O_DIRECTORY
                    next_fd = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = next_fd
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise LayoutError(f"OCI member is not a regular file: {name}")
                raw = os.fdopen(fd, "rb")
                fd = -1
                with raw:
                    yield raw
            finally:
                if fd >= 0:
                    os.close(fd)
        except (OSError, tarfile.TarError, EOFError) as exc:
            raise LayoutError(f"Cannot read OCI member: {name}") from exc

    def _read_json(self, name: str, *, limit: int = _MAX_JSON) -> dict:
        with self._open_member(name) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise LayoutError(f"OCI JSON exceeds size limit: {name}")
        return _parse_json(data)

    @contextmanager
    def open_blob(self, descriptor: dict) -> Iterator[_VerifyingReader]:
        digest, size = _descriptor(descriptor)
        name = "blobs/sha256/" + digest.split(":", 1)[1]
        with self._open_member(name) as raw:
            stream = _VerifyingReader(raw, digest, size)
            yield stream
            stream.finish()

    def _blob_json(self, descriptor: dict) -> dict:
        _, size = _descriptor(descriptor)
        if size > _MAX_JSON:
            raise LayoutError("OCI JSON blob exceeds size limit")
        with self.open_blob(descriptor) as stream:
            data = stream.read(_MAX_JSON + 1)
        return _parse_json(data)

    @staticmethod
    def _validate_index(index: dict) -> None:
        if type(index.get("schemaVersion")) is not int or index["schemaVersion"] != 2:
            raise LayoutError("Unsupported OCI index schema version")
        if "mediaType" in index and (not isinstance(index["mediaType"], str) or index["mediaType"] not in _INDEX_TYPES):
            raise LayoutError("Unsupported OCI index media type")
        if not isinstance(index.get("manifests"), list):
            raise LayoutError("OCI index is missing its manifests list")

    def images(self) -> list[Image]:
        result: list[Image] = []
        visited = 0

        def walk(descriptor: object, inherited_platform: str | None, ancestors: frozenset[str]) -> None:
            nonlocal visited
            visited += 1
            if visited > _MAX_NODES or len(ancestors) >= _MAX_DEPTH:
                raise LayoutError("OCI manifest traversal limit exceeded")
            digest, _ = _descriptor(descriptor)
            assert isinstance(descriptor, dict)
            annotations = descriptor.get("annotations", {})
            if not isinstance(annotations, dict) or any(not isinstance(v, str) for v in annotations.values()):
                raise LayoutError("Invalid OCI descriptor annotations")
            if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
                return
            if digest in ancestors:
                raise LayoutError("Cycle in OCI image indexes")
            platform = _platform(descriptor.get("platform")) or inherited_platform
            media_type = descriptor.get("mediaType")
            if not isinstance(media_type, str) or media_type not in _INDEX_TYPES | _IMAGE_TYPES:
                raise LayoutError(f"Unsupported OCI manifest media type: {media_type}")
            manifest = self._blob_json(descriptor)
            if manifest.get("mediaType", media_type) != media_type:
                raise LayoutError("Manifest media type disagrees with its descriptor")
            if media_type in _INDEX_TYPES:
                self._validate_index(manifest)
                for child in manifest["manifests"]:
                    walk(child, platform, ancestors | {digest})
                return
            if type(manifest.get("schemaVersion")) is not int or manifest["schemaVersion"] != 2:
                raise LayoutError("Unsupported image manifest schema version")
            artifact_type = manifest.get("artifactType")
            if artifact_type is not None and not isinstance(artifact_type, str):
                raise LayoutError("Invalid image artifact type")
            if artifact_type in _ATTESTATION_TYPES:
                return
            config = manifest.get("config")
            _descriptor(config)
            if not isinstance(config.get("mediaType"), str) or config["mediaType"] not in _CONFIG_TYPES:
                raise LayoutError("Unsupported image config media type")
            config_data = self._blob_json(config)
            config_platform = _platform(config_data, required=True)
            assert config_platform is not None
            layers = manifest.get("layers")
            if not isinstance(layers, list):
                raise LayoutError("Image manifest is missing its layers list")
            for layer in layers:
                _descriptor(layer)
                if not isinstance(layer.get("mediaType"), str):
                    raise LayoutError("Layer descriptor is missing its media type")
            if "unknown" in config_platform.split("/")[:2]:
                raise LayoutError("Image has an unknown runnable platform")
            result.append(Image(digest, platform, config_platform, tuple(layers)))

        for descriptor in self._index["manifests"]:
            walk(descriptor, None, frozenset())
        if not result:
            raise LayoutError("OCI layout contains no runnable images")
        return result


@contextmanager
def open_layout(path: str | Path) -> Iterator[Layout]:
    """Open a local OCI layout directory or tar archive, without extraction."""
    fd = -1
    try:
        fd = _open_host_path(path)
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            yield Layout(directory_fd=fd)
        elif stat.S_ISREG(mode):
            raw = os.fdopen(fd, "rb")
            fd = -1
            with raw:
                with tarfile.open(fileobj=raw, mode="r:*") as archive:
                    yield Layout(archive=archive)
        else:
            raise LayoutError("OCI input must be a regular archive or directory")
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise LayoutError("Cannot open OCI layout or archive") from exc
    finally:
        if fd >= 0:
            os.close(fd)
