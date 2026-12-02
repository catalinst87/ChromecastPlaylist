"""Allow ``python -m chromecastplaylist``."""

import sys

from chromecastplaylist.cli import main

if __name__ == "__main__":
    sys.exit(main())
