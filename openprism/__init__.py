"""OpenPrism - an open source scientific graphing and statistics workbench."""

import os as _os

# Single-threaded BLAS: makes forked analysis workers safe and keeps one user's
# computation from using every CPU core.
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    _os.environ.setdefault(_v, "1")

# The release number: raise it with every change worth naming, and add an entry to CHANGELOG.md.
__version__ = "1.6.1"


def _git_build() -> str:
    """Short id of the git commit of this checkout, read straight from .git (no git needed); "" if not a checkout.
    With the version it names exactly which code is running (shown in the status bar, /api/health, start-up)."""
    g = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".git")
    try:
        with open(_os.path.join(g, "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
        if not head.startswith("ref: "):
            return head[:7]
        ref = head[5:]
        p = _os.path.join(g, *ref.split("/"))
        if _os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return f.read().strip()[:7]
        with open(_os.path.join(g, "packed-refs"), encoding="utf-8") as f:
            for line in f:
                if line.rstrip().endswith(" " + ref):
                    return line[:7]
    except OSError:
        pass
    return ""


__build__ = _git_build()
VERSION_TEXT = f"OpenPrism {__version__}" + (f" (build {__build__})" if __build__ else "")
