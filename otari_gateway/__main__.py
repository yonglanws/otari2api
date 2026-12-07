"""Allow ``python -m otari_gateway``."""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
