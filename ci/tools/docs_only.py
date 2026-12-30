#!/usr/bin/env python3
"""Identify documentation-only PRs from the exact trees checked out by CI."""

import os
import subprocess

# Report both paths of a rename so moving source into a .md file still builds.
changed = subprocess.check_output(
    [
        "git",
        "diff",
        "--no-renames",
        "--name-only",
        "-z",
        os.environ["BASE_SHA"],
        os.environ["GITHUB_SHA"],
        "--",
    ]
)
paths = changed.split(b"\0")[:-1]
docs_only = bool(paths) and all(path.endswith(b".md") or path == b"CHANGES" for path in paths)
print("docs_only=true" if docs_only else "docs_only=false")
