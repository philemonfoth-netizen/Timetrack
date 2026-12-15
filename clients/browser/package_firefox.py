import shutil
from pathlib import Path


SOURCE_DIR = Path(__file__).resolve().parent
PACKAGE_FILES = ("background.js", "options.html", "options.js")


def build_firefox_package(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SOURCE_DIR / "manifest.firefox.json", destination / "manifest.json")
    for filename in PACKAGE_FILES:
        shutil.copyfile(SOURCE_DIR / filename, destination / filename)


if __name__ == "__main__":
    output_dir = SOURCE_DIR / "firefox-build"
    build_firefox_package(output_dir)
    print(f"Firefox extension package created at {output_dir}")
