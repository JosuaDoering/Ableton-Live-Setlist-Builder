"""PyInstaller entry point for the standalone macOS app."""

import multiprocessing

from ableton_live_setlist_builder.gui import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
