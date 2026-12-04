#!/usr/bin/env bash
set -euo pipefail

fixture_dir=$(mktemp -d)
trap 'rm -rf -- "$fixture_dir"' EXIT
python3 tools/package.py "$fixture_dir"/oci-arch-check.pyz
mkdir "$fixture_dir"/context

cat > "$fixture_dir/main.go" <<'GO'
package main

func main() {}
GO

for arch in amd64 arm64; do
    CGO_ENABLED=0 GOOS=linux GOARCH="$arch" GOTOOLCHAIN=local GO111MODULE=off \
        go build -trimpath -o "$fixture_dir/context/bin-$arch" "$fixture_dir/main.go"
done

cat > "$fixture_dir/context/Dockerfile" <<'DOCKER'
FROM scratch
ARG TARGETARCH
COPY bin-${TARGETARCH} /tool
ENTRYPOINT ["/tool"]
DOCKER

docker buildx build --platform linux/amd64,linux/arm64 \
    --provenance=mode=min --sbom=false \
    --output "type=oci,dest=$fixture_dir/good.tar" "$fixture_dir/context"

python3 "$fixture_dir/oci-arch-check.pyz" --json "$fixture_dir/good.tar" /tool > "$fixture_dir/good.json"

cat > "$fixture_dir/context/Dockerfile" <<'DOCKER'
FROM scratch
COPY bin-amd64 /tool
ENTRYPOINT ["/tool"]
DOCKER

docker buildx build --platform linux/arm64 \
    --provenance=false --sbom=false \
    --output "type=oci,dest=$fixture_dir/mismatch.tar" "$fixture_dir/context"

result=0
python3 "$fixture_dir/oci-arch-check.pyz" --json "$fixture_dir/mismatch.tar" /tool \
    > "$fixture_dir/mismatch.json" || result=$?
test "$result" -eq 1

python3 - "$fixture_dir" <<'PY'
import json
from pathlib import Path
import sys

fixtures = Path(sys.argv[1])
good = json.loads((fixtures / "good.json").read_text())
mismatch = json.loads((fixtures / "mismatch.json").read_text())
good_results = {
    image["platform"]: (image["status"], image["files"][0]["binary_arch"])
    for image in good["images"]
}
assert good_results == {
    "linux/amd64": ("ok", "amd64"),
    "linux/arm64": ("ok", "arm64"),
}, good
image, = mismatch["images"]
assert image["platform"] == "linux/arm64" and image["status"] == "file-findings", mismatch
assert image["files"][0]["binary_arch"] == "amd64", mismatch
assert image["files"][0]["status"] == "arch-mismatch", mismatch
print("Buildx OCI exports: amd64 and arm64 match; mislabeled arm64 image rejected.")
PY
