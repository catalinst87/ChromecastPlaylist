"""Entry script of the PyInstaller build: the same ``main`` as ``python -m chromecastplaylist``."""

import sys

from chromecastplaylist.cli import main

sys.exit(main())
