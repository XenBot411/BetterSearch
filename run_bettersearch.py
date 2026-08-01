"""PyInstaller entry script.

PyInstaller builds a script, not a package, and running a package entry point
through `-m` is awkward inside a frozen bundle. This file exists only to give
the bundler a plain script that hands straight off to `bettersearch.main`.
"""

import multiprocessing
import sys

from bettersearch.main import main

if __name__ == "__main__":
    # Harmless when frozen single-threaded; required if a future version ever
    # uses multiprocessing, because the Windows spawn method re-executes the
    # exe and would otherwise open a second window.
    multiprocessing.freeze_support()
    sys.exit(main())
