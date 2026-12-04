"""Build the standalone Python ZIP application from this checkout."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    checkout = Path(__file__).resolve().parents[1]
    sources = [checkout / "LICENSE", *sorted((checkout / "oci_arch_check").glob("*.py"))]

    with ZipFile(args.output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(
            "__main__.py",
            "from oci_arch_check.__main__ import main\n\nraise SystemExit(main())\n",
        )
        for source in sources:
            archive.writestr(source.relative_to(checkout).as_posix(), source.read_bytes())


if __name__ == "__main__":
    main()
