# Tag-Driven Versioning Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace manual `__version__.py` with `hatch-vcs` so version is derived from git tags — release becomes `git tag vX.Y.Z && git push --tags`.

**Architecture:** `hatch-vcs` reads the version from git tags at build/install time, generating a `_version.py` file. All consumers import `__version__` from the package `__init__.py`, which re-exports from the generated file.

**Tech Stack:** hatch-vcs, hatchling

---

### Task 1: Switch to hatch-vcs and update all version imports

**Files:**
- Modify: `pyproject.toml`
- Delete: `src/livestream_list/__version__.py`
- Modify: `src/livestream_list/__init__.py`
- Modify: `src/livestream_list/gui/app.py:19`
- Modify: `src/livestream_list/gui/dialogs/about.py:10`
- Modify: `src/livestream_list/gui/dialogs/export.py:18`
- Modify: `.gitignore`

- [ ] **Step 1: Update pyproject.toml build system**

In `pyproject.toml`, make these changes:

Line 2 — change build requires:
```toml
requires = ["hatchling", "hatch-vcs"]
```

Lines 62-63 — replace the version section:
```toml
[tool.hatch.version]
source = "vcs"

[tool.hatch.build.hooks.vcs]
version-file = "src/livestream_list/_version.py"
```

- [ ] **Step 2: Delete `__version__.py`**

```bash
rm src/livestream_list/__version__.py
```

- [ ] **Step 3: Update `__init__.py`**

Replace the entire contents of `src/livestream_list/__init__.py` with:

```python
"""Livestream List - A Linux application for monitoring livestreams."""

try:
    from ._version import __version__
except ImportError:
    __version__ = "0.0.0.dev0"
```

- [ ] **Step 4: Update import in `gui/app.py`**

In `src/livestream_list/gui/app.py`, line 19, change:

```python
from ..__version__ import __version__
```

to:

```python
from .. import __version__
```

- [ ] **Step 5: Update import in `gui/dialogs/about.py`**

In `src/livestream_list/gui/dialogs/about.py`, line 10, change:

```python
from ...__version__ import __version__
```

to:

```python
from ... import __version__
```

- [ ] **Step 6: Update import in `gui/dialogs/export.py`**

In `src/livestream_list/gui/dialogs/export.py`, line 18, change:

```python
from ...__version__ import __version__
```

to:

```python
from ... import __version__
```

- [ ] **Step 7: Add `_version.py` to `.gitignore`**

Append to `.gitignore`:

```
# hatch-vcs generated version file
src/livestream_list/_version.py
```

- [ ] **Step 8: Reinstall the package to generate `_version.py`**

```bash
pip install -e ".[dev]"
```

This generates `src/livestream_list/_version.py` from the latest git tag.

- [ ] **Step 9: Verify version is correct**

```bash
python -c "from livestream_list import __version__; print(__version__)"
```

Expected: version string derived from latest tag (e.g., `1.7.2` or `1.7.2.devN+gHASH` if commits exist after tag).

- [ ] **Step 10: Run full test suite**

Run: `cd /home/joely/livestream.list.qt && .venv/bin/python -m pytest tests/ -v`
Expected: All tests PASS

- [ ] **Step 11: Lint and type-check**

Run: `cd /home/joely/livestream.list.qt && .venv/bin/python -m ruff check src/livestream_list/__init__.py src/livestream_list/gui/app.py src/livestream_list/gui/dialogs/about.py src/livestream_list/gui/dialogs/export.py && .venv/bin/python -m mypy src/livestream_list/__init__.py src/livestream_list/gui/app.py src/livestream_list/gui/dialogs/about.py src/livestream_list/gui/dialogs/export.py`
Expected: No errors

- [ ] **Step 12: Commit**

```bash
git add pyproject.toml src/livestream_list/__init__.py src/livestream_list/gui/app.py src/livestream_list/gui/dialogs/about.py src/livestream_list/gui/dialogs/export.py .gitignore
git rm src/livestream_list/__version__.py
git commit -m "Switch to hatch-vcs tag-driven versioning"
```
