"""The ontology moved to Apache Ossie (ADR-0013): the old format must not creep back."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_OLD = re.compile(rb"foundry|palantir|ghost-ontology", re.IGNORECASE)


def test_no_tracked_file_names_the_old_ontology_format():
    """ADRs are history and may name it; this file has to, to look for it."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    allowed = Path(__file__).resolve()
    found = [
        name
        for name in filter(None, listed)
        if not name.startswith("docs/adr/")
        and (path := ROOT / name).resolve() != allowed
        and path.is_file()
        and (_OLD.search(name.encode()) or _OLD.search(path.read_bytes()))
    ]
    assert found == []
