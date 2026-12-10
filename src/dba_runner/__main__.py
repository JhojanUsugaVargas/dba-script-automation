"""Module execution entrypoint (`python -m dba_runner`)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
