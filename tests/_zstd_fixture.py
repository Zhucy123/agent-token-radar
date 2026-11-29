"""Compress fixtures with whatever zstd the machine has.

DSH session logs are zstd-framed, and several tests have to build one. Python
3.14 ships ``compression.zstd``; 3.11-3.13 need the third-party ``zstandard``
package. Either compressor is fine here -- the tests care about the adapter
reading the result, not about which library wrote it. If neither is installed
the test is skipped, not errored: a missing optional decoder is not a failure
of the code under test.

This module must NOT be named ``_zstd``. CPython 3.14 ships a built-in C
extension called ``_zstd`` (``DLLs/_zstd.pyd``) that ``compression.zstd``
imports; because ``tests/`` is on ``sys.path``, a local ``_zstd.py`` wins that
lookup and ``from compression import zstd`` then fails with "cannot import
name 'ZstdCompressor' from '_zstd'". Three tests errored on a machine with a
perfectly good stdlib zstd for exactly this reason.
"""

from __future__ import annotations

import unittest


def zstd_compress(data: bytes) -> bytes:
    """Compress ``data`` or skip the calling test if no encoder is available."""
    try:
        from compression import zstd as std_zstd
        return std_zstd.compress(data)
    except ModuleNotFoundError:
        # No stdlib module at all. A local module shadowing the C extension is
        # ImportError instead, and must not be swallowed: it means this helper
        # is misnamed again, not that the machine lacks a compressor.
        pass
    try:
        import zstandard
        return zstandard.compress(data)
    except ModuleNotFoundError:
        raise unittest.SkipTest(
            "no zstd compressor: use Python 3.14+ or pip install zstandard"
        ) from None
