"""Read selected files from an OCI image without extracting image contents.

Only metadata and the first 64 bytes of regular files are retained.  All path
and link operations take place in an in-memory, image-rooted namespace.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import gzip
import posixpath
import tarfile
import zlib


class RootfsError(ValueError):
    """A layer cannot be interpreted safely or uses unsupported compression."""


@dataclass(frozen=True)
class ResolvedFile:
    resolved_path: str | None
    status: str
    size: int | None = None
    header: bytes = b""


@dataclass(frozen=True)
class _Node:
    kind: str
    size: int | None = None
    header: bytes = b""
    target: str = ""


_DIRECTORY = _Node("directory")
_PLAIN = {
    "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.oci.image.layer.nondistributable.v1.tar",
    "application/vnd.docker.image.rootfs.diff.tar",
}
_GZIP = {
    "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.oci.image.layer.nondistributable.v1.tar+gzip",
    "application/vnd.docker.image.rootfs.diff.tar.gzip",
    "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip",
}
_ZSTD = {
    "application/vnd.oci.image.layer.v1.tar+zstd",
    "application/vnd.oci.image.layer.nondistributable.v1.tar+zstd",
}


def _member_path(name: str) -> str:
    # Rooted/traversing archive names are not valid OCI layer member paths.
    # Link targets, unlike member names, may legitimately contain '..'.
    if not isinstance(name, str) or "\0" in name or name.startswith("/"):
        raise RootfsError("layer contains an invalid absolute or NUL member path")
    if ".." in name.split("/"):
        raise RootfsError("layer member path contains '..'")
    return posixpath.normpath("/" + name)


def _link_target(name: str, parent: str = "/") -> str:
    if not name or "\0" in name:
        raise RootfsError("layer contains an empty or NUL link target")
    # A leading double slash has no host-specific meaning inside an image.
    # Keep '..' until lookup: a symlink before it can change which directory
    # '..' refers to.  Lexically normalizing here would silently pick a wrong file.
    return "/" + posixpath.join(parent, name).lstrip("/")


def _remove(nodes: dict[str, _Node], path: str, *, children_only=False) -> None:
    existing_node = nodes.get(path)
    if existing_node is None:
        return
    if existing_node.kind != "directory":
        if not children_only:
            del nodes[path]
        return
    prefix = path.rstrip("/") + "/"
    for existing in list(nodes):
        if existing.startswith(prefix) or (not children_only and existing == path):
            if existing != "/":
                del nodes[existing]


def _lookup(nodes: dict[str, _Node], path: str, *, follow_final=True):
    """Return (status, actual path, node), never consulting the host filesystem."""
    remaining = path.lstrip("/").split("/") if path != "/" else []
    current = "/"
    links = 0
    followed_link = False
    while remaining:
        component, *remaining = remaining
        if component in {"", "."}:
            continue
        if component == "..":
            current = posixpath.dirname(current)
            continue
        current = posixpath.join(current, component)
        node = nodes.get(current)
        if node is None:
            return ("unresolved-link" if followed_link else "missing", None, None)
        if node.kind == "hardlink":
            return "unresolved-link", None, None
        if node.kind == "symlink" and (remaining or follow_final):
            links += 1
            if links > 40:
                return "unresolved-link", None, None
            followed_link = True
            target = _link_target(node.target, posixpath.dirname(current))
            remaining = (target.lstrip("/").split("/") if target != "/" else []) + remaining
            current = "/"
        elif remaining and node.kind != "directory":
            return ("unresolved-link" if followed_link else "not-regular", current, node)
    node = nodes.get(current)
    if node is None:
        return ("unresolved-link" if followed_link else "missing", None, None)
    if node.kind == "hardlink":
        return "unresolved-link", None, None
    return "ok", current, node


def _put(nodes: dict[str, _Node], path: str, node: _Node) -> None:
    if path == "/":
        if node.kind != "directory":
            raise RootfsError("layer attempts to replace the image root with a non-directory")
        return
    # Link ancestors make extraction semantics ambiguous across unpackers.
    # Reject such writes instead of silently destroying the link or following it.
    parts = path.strip("/").split("/")
    parent = ""
    for part in parts[:-1]:
        parent += "/" + part
        existing_parent = nodes.get(parent)
        if existing_parent is not None and existing_parent.kind in {"symlink", "hardlink"}:
            raise RootfsError(f"unsupported layer entry beneath link ancestor: {parent}")
        nodes[parent] = _DIRECTORY
    existing_node = nodes.get(path)
    # New files and non-directory replacements are ordinary O(1) assignments.
    # Only replacing a directory needs a subtree scan.
    if existing_node is not None and existing_node.kind == "directory" and node.kind != "directory":
        _remove(nodes, path)
    nodes[path] = node


def _resolve_pending(nodes: dict[str, _Node], pending: dict[str, _Node]) -> None:
    # Resolve forward references at the earliest point their target exists.
    # Once resolved, the immutable node is an inode snapshot: replacing the
    # target path later does not change a hard link already created.
    changed = True
    while changed and pending:
        changed = False
        for path, placeholder in list(pending.items()):
            if nodes.get(path) is not placeholder:
                del pending[path]
                continue
            status, _, target = _lookup(nodes, placeholder.target, follow_final=False)
            if status == "ok" and target is not None:
                if target.kind == "directory":
                    raise RootfsError("layer contains a hard link to a directory")
                nodes[path] = target
                del pending[path]
                changed = True


def _read_layer(layout, descriptor):
    media_type = descriptor.get("mediaType")
    if media_type not in _PLAIN | _GZIP | _ZSTD:
        raise RootfsError(f"unsupported layer media type: {media_type!r}")
    entries = []
    removals = []
    opaque = []
    compression_errors = ()
    try:
        with ExitStack() as stack:
            raw = stack.enter_context(layout.open_blob(descriptor))
            stream = raw
            if media_type in _GZIP:
                stream = stack.enter_context(gzip.GzipFile(fileobj=raw, mode="rb"))
            elif media_type in _ZSTD:
                try:
                    from compression.zstd import ZstdFile, ZstdError
                except ImportError as exc:
                    raise RootfsError("zstd layers require Python 3.14+ with compression.zstd support") from exc
                compression_errors = (ZstdError,)
                stream = stack.enter_context(ZstdFile(raw, mode="rb"))
            archive = stack.enter_context(tarfile.open(fileobj=stream, mode="r|"))
            for member in archive:
                path = _member_path(member.name)
                basename = posixpath.basename(path)
                parent = posixpath.dirname(path)
                if basename == ".wh..wh..opq":
                    opaque.append(parent)
                    continue
                if basename.startswith(".wh."):
                    victim = basename[4:]
                    if not victim or victim in {".", ".."}:
                        raise RootfsError("layer contains an invalid whiteout name")
                    removals.append(posixpath.join(parent, victim))
                    continue
                if member.size < 0:
                    raise RootfsError("layer member has a negative size")
                if member.isreg():
                    source = archive.extractfile(member)
                    if source is None:
                        raise RootfsError("cannot read regular layer member")
                    with source:
                        header = source.read(min(64, member.size))
                    if len(header) != min(64, member.size):
                        raise RootfsError("truncated regular layer member")
                    node = _Node("regular", member.size, header)
                elif member.isdir():
                    node = _DIRECTORY
                elif member.issym():
                    _link_target(member.linkname, parent)
                    node = _Node("symlink", target=member.linkname)
                elif member.islnk():
                    node = _Node("hardlink", target=_link_target(member.linkname))
                else:
                    node = _Node("special")
                entries.append((path, node))
            # tar iteration stops at end markers, often before the compression
            # trailer.  Drain to validate checksums/truncation without buffering.
            while stream.read(1024 * 1024):
                pass
    except RootfsError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) + compression_errors as exc:
        raise RootfsError(f"invalid layer archive or compression: {exc}") from exc
    return entries, removals, opaque


def read_files(layout, layers, paths) -> dict[str, ResolvedFile]:
    """Resolve absolute image paths after applying base-to-top OCI layers.

    ``layout.open_blob(descriptor)`` must provide a binary sequential reader.
    Whiteouts affect only previous layers, regardless of their archive order.
    Unresolvable/looping symbolic and hard links return ``unresolved-link``.
    """
    nodes = {"/": _DIRECTORY}
    for descriptor in layers:
        entries, removals, opaque = _read_layer(layout, descriptor)
        for path in opaque:
            _remove(nodes, path, children_only=True)
        for path in removals:
            _remove(nodes, path)
        pending = {}
        for path, node in entries:
            if node.kind == "hardlink":
                status, _, target = _lookup(nodes, node.target, follow_final=False)
                if status == "ok" and target is not None:
                    if target.kind == "directory":
                        raise RootfsError("layer contains a hard link to a directory")
                    node = target
                else:
                    pending[path] = node
            _put(nodes, path, node)
            _resolve_pending(nodes, pending)
    results = {}
    for path in paths:
        status, resolved, node = _lookup(nodes, path)
        if status != "ok":
            results[path] = ResolvedFile(resolved, status)
        elif node.kind != "regular":
            results[path] = ResolvedFile(resolved, "not-regular")
        else:
            results[path] = ResolvedFile(resolved, "ok", node.size, node.header)
    return results
