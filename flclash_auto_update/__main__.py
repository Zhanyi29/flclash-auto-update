"""Allow running the package via ``python -m flclash_auto_update``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
