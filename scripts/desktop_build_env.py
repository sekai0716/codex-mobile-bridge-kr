"""Keep a running Linux gateway's private libraries out of a new build."""
import os
import re
from pathlib import Path


def linux_build_env(env):
    clean = env.copy()
    for key in ('LD_LIBRARY_PATH', 'LD_LIBRARY_PATH_ORIG'):
        if key not in clean:
            continue
        entries = re.split(r'[:;]', clean[key])
        kept = [entry for entry in entries
                if Path(os.path.normpath(entry)).parts[-2:] != ('gateway', '_internal')]
        if kept == entries:
            continue
        if any(kept):
            clean[key] = ':'.join(kept)
        else:
            del clean[key]
    return clean


def check_libpython(bundle, expected):
    packaged = bundle / expected.name
    mismatch = f'Packaged libpython does not match the build interpreter: {packaged} vs {expected}'
    if not packaged.is_file() or not expected.is_file():
        raise RuntimeError(mismatch)
    # Rebuilding can replace a library without changing its size or timestamp.
    # Compare the current bytes without filecmp's metadata-keyed result cache.
    with packaged.open('rb') as actual, expected.open('rb') as source:
        block_size = 1024 * 1024
        while True:
            chunk = source.read(block_size)
            if actual.read(block_size) != chunk:
                raise RuntimeError(mismatch)
            if not chunk:
                return
