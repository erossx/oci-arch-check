# oci-arch-check

Check whether ELF executables in a local OCI image layout match the CPU architecture the image declares. The CLI reads the image layers without starting a container or using an emulator.

[한국어 안내](README.ko.md)

An image can be labeled `linux/amd64` while its programs are built for AArch64. It can also advertise 32-bit ARM and contain an AArch64 startup helper. Both scenarios can pass a check of image metadata and fail on the target host. [Kiri #434](https://github.com/libracoder/kiri/issues/434) · [shinsenter/php #478](https://github.com/shinsenter/php/issues/478)

## Quick start

Download `oci-arch-check.pyz` and `oci-arch-check.pyz.sha256` together. The CLI uses Python 3.10 or later on macOS and Linux. [GitHub release](https://github.com/erossx/oci-arch-check/releases/tag/v0.1.0)

```sh
shasum -a 256 -c oci-arch-check.pyz.sha256   # macOS
# sha256sum -c oci-arch-check.pyz.sha256    # Linux

python3 oci-arch-check.pyz image.tar /usr/local/bin/app
python3 oci-arch-check.pyz --json --platform linux/arm64 image.tar /usr/local/bin/app /bin/busybox
```

Pass an OCI image-layout directory or its tar archive and one or more absolute paths inside the image. The default is to inspect each image variant. Repeat `--platform` to select variants. A selector such as `linux/arm` includes its variants, and `linux/arm/v7` selects that explicit variant. Choose the ELF programs you need to check, such as a launcher binary or the interpreter of an entrypoint script.

A Docker Buildx builder with the OCI exporter can supply the archive. Run the check after building and before publishing the multi-platform image. [Docker OCI exporter](https://docs.docker.com/build/exporters/oci-docker/)

```sh
docker buildx build --platform linux/amd64,linux/arm64 --output type=oci,dest=image.tar .
python3 oci-arch-check.pyz image.tar /usr/local/bin/app
```

## Reading results

Each image shows its selected platform, manifest digest and result. For each requested file the report shows the actual CPU architecture, when available. It resolves symbolic links within the image and reports a difference between the index and config platforms.

| Image status | Meaning |
| --- | --- |
| `ok` | Each selected executable architecture agrees with the image platform. |
| `platform-mismatch` | The image index and config declare conflicting platforms. |
| `unsupported-platform` | The platform is outside this release's ELF checks. |
| `file-findings` | At least one requested file could not be confirmed. |

Mismatch, missing file, empty file, a non-ELF file such as a shell script, an invalid or unsupported ELF header, a nonregular entry and an unresolved link have distinct file statuses.

| Exit code | Meaning |
| --- | --- |
| `0` | All requested checks passed. |
| `1` | One or more findings. |
| `2` | Unusable input, invalid command or no matching image. |

`--json` produces `schema_version: 1` with the same findings for CI. Each item in `images` has `digest`, `platform`, `index_platform`, `config_platform`, `status` and `files`. The file entries use `path`, `resolved_path`, `status`, `binary_arch` and `size`. Values unavailable for a check are `null`.

## Scope

- Linux images with little-endian `amd64`, `arm64` and 32-bit `arm` ELF headers. An ARM result verifies the CPU family and ELF class. Specific ISA extensions and ARM variants require a runtime test.
- Plain and gzip-compressed layers. Zstandard layers require Python 3.14 or later with its `compression.zstd` module.
- Containers with shell-based entrypoints can be checked by naming the interpreter or the ELF program launched by the script. Inspecting the header covers architecture only. Dynamic libraries, execution permissions and application startup need separate testing.
- The CLI verifies blob digests, reads selected OCI layouts locally, and leaves the image files untouched.

## Verify from source

```sh
python3 -B -m unittest discover -s tests -v
python3 tools/package.py oci-arch-check.pyz
```

GitHub Actions also builds real OCI archives from small Go executables for Linux amd64 and ARM64. It checks both valid variants and a deliberately mislabeled archive. The fixture can be run with `bash tests/check-buildx.sh` on Linux with Go and a Docker Buildx builder that supports the OCI exporter.

MIT License.
