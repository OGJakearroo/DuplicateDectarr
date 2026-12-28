"""Path handling. The rules differ per platform, so there is one module for each:

- paths_win.py: drives, mapped drives and UNC shares; case-insensitive.
- paths_posix.py: Linux mount points; case-sensitive.

Both offer the same functions. The rest of the engine only uses ``paths``.
"""
import sys

if sys.platform == "win32":
    from .paths_win import *        # noqa: F401,F403
else:
    from .paths_posix import *      # noqa: F401,F403
