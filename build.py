from pathlib import Path
from shutil import copytree


ROOT = Path(__file__).resolve().parent
STATIC_SOURCE = ROOT / "static"
VERCEL_PUBLIC_STATIC = ROOT / "public" / "static"


def main():
    if not STATIC_SOURCE.is_dir():
        raise FileNotFoundError(f"Static asset folder not found: {STATIC_SOURCE}")

    copytree(STATIC_SOURCE, VERCEL_PUBLIC_STATIC, dirs_exist_ok=True)
    print(f"Copied static assets to {VERCEL_PUBLIC_STATIC}")


if __name__ == "__main__":
    main()
