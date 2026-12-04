# oci-arch-check

OCI 이미지에 표시된 CPU 아키텍처와 내부 ELF 실행 파일이 일치하는지 확인합니다. 이미지 레이어를 읽어서 검사하므로 컨테이너를 실행하거나 에뮬레이터를 사용할 필요가 없습니다.

[English](README.md)

Kiri 사용자는 `linux/amd64`로 표시된 이미지에서 AArch64 실행 파일을 발견했습니다. PHP 이미지 사용자도 32비트 ARM 이미지에 AArch64 시작 프로그램이 들어 있어 실행에 실패했습니다. 두 사례처럼 플랫폼 표기가 맞아 보여도 내부 파일을 별도로 확인할 필요가 있습니다. [Kiri #434](https://github.com/libracoder/kiri/issues/434) · [shinsenter/php #478](https://github.com/shinsenter/php/issues/478)

## 실행

`oci-arch-check.pyz`와 `oci-arch-check.pyz.sha256`을 함께 내려받습니다. macOS나 Linux에서 Python 3.10 이상으로 실행할 수 있습니다. [GitHub 릴리스](https://github.com/erossx/oci-arch-check/releases/tag/v0.1.0)

```sh
shasum -a 256 -c oci-arch-check.pyz.sha256   # macOS
# sha256sum -c oci-arch-check.pyz.sha256    # Linux

python3 oci-arch-check.pyz image.tar /usr/local/bin/app
python3 oci-arch-check.pyz --json --platform linux/arm64 image.tar /usr/local/bin/app /bin/busybox
```

OCI 이미지 레이아웃 폴더나 tar 파일과 이미지 안의 절대 경로를 지정합니다. 기본 동작은 각 플랫폼을 모두 검사하는 것입니다. `--platform`을 반복해 대상을 고를 수 있습니다. `linux/arm`은 여러 ARM 변형을 포함하고, `linux/arm/v7`은 명시된 해당 변형을 선택합니다.

Docker Buildx에서 OCI 내보내기를 지원하는 빌더를 사용하면 아카이브를 만들 수 있습니다. CI에서는 이미지 빌드가 끝난 뒤 배포 전에 실행합니다. [Docker OCI 내보내기](https://docs.docker.com/build/exporters/oci-docker/)

```sh
docker buildx build --platform linux/amd64,linux/arm64 --output type=oci,dest=image.tar .
python3 oci-arch-check.pyz image.tar /usr/local/bin/app
```

## 결과 읽기

이미지의 플랫폼과 매니페스트 해시, 파일별 판정이 표시됩니다. 이미지 안의 심볼릭 링크를 따라가 실제 파일을 확인하고, 인덱스와 이미지 설정의 플랫폼 표기가 충돌하면 함께 보여줍니다.

| 이미지 상태 | 의미 |
| --- | --- |
| `ok` | 지정한 모든 파일의 아키텍처가 표기와 일치합니다. |
| `platform-mismatch` | 이미지 인덱스와 이미지 설정의 플랫폼 표기가 다릅니다. |
| `unsupported-platform` | 이번 버전이 검사하는 ELF 플랫폼 범위 밖입니다. |
| `file-findings` | 하나 이상의 파일에서 확인이 필요한 항목을 발견했습니다. |

파일 상태는 아키텍처 불일치, 파일 없음, 빈 파일, 비 ELF 파일, 잘못됐거나 지원하지 않는 ELF 헤더, 일반 파일이 아닌 경로, 해석할 수 없는 링크를 구분합니다.

| 종료 코드 | 의미 |
| --- | --- |
| `0` | 요청한 검사를 모두 통과했습니다. |
| `1` | 하나 이상의 확인 항목이 있습니다. |
| `2` | 입력 오류, 잘못된 실행 옵션, 일치하는 이미지 없음 중 하나입니다. |

`--json`을 사용하면 CI에서 처리할 수 있는 `schema_version: 1` 형식으로 결과를 받습니다. `images`는 플랫폼, 매니페스트 해시, 이미지 상태와 `files`를 담습니다. 각 파일에는 `path`, `resolved_path`, `status`, `binary_arch`, `size`가 있으며 확인할 수 없는 값은 `null`입니다.

## 검사 범위

- Linux 이미지의 리틀엔디언 `amd64`, `arm64`, 32비트 `arm` ELF 헤더를 검사합니다. ARM 명령어 세부 버전, 동적 라이브러리와 실제 시작 동작은 별도 실행 테스트가 필요합니다.
- 비압축 및 gzip 레이어를 검사합니다. zstd 레이어는 `compression.zstd`를 제공하는 Python 3.14 이상이 필요합니다.
- 시작 경로가 셸 스크립트라면 사용하는 인터프리터나 스크립트가 호출하는 ELF 실행 파일의 경로를 지정합니다.
- 이미지 레이어는 읽기 전용으로 처리하며 Blob의 SHA-256을 확인합니다.

## 소스에서 검증

```sh
python3 -B -m unittest discover -s tests -v
python3 tools/package.py oci-arch-check.pyz
```

GitHub Actions에서는 amd64와 ARM64용 Go 실행 파일을 교차 컴파일해 Docker Buildx로 OCI 아카이브를 만듭니다. 두 정상 변형과 표기를 잘못 붙인 아카이브가 구분되는지 확인합니다. Go와 OCI 내보내기를 지원하는 Docker Buildx 빌더가 있는 Linux에서 `bash tests/check-buildx.sh`로 같은 검증을 실행할 수 있습니다.

MIT 라이선스.
