# Tag-Driven Versioning Design

## Goal

Replace manual `__version__.py` with `hatch-vcs` so the version is derived from git tags. Release becomes `git tag vX.Y.Z && git push --tags` — no file edits, no PRs for version bumps.

## Current State

- `src/livestream_list/__version__.py` contains `__version__ = "1.7.2"` (hardcoded)
- `src/livestream_list/__init__.py` contains a stale `__version__ = "0.1.0"`
- `pyproject.toml` uses `[tool.hatch.version] path = "src/livestream_list/__version__.py"`
- 4 consumers import `from ...__version__ import __version__` (app.py, about.py, export.py) or `from ..__version__` (app.py)
- CI extracts version from tag (`GITHUB_REF#refs/tags/v`) — already tag-driven for build artifacts
- PyInstaller (Windows) does `pip install -e .` before building
- Flatpak builds from git checkout with tag present

## Changes

### 1. pyproject.toml

- Add `hatch-vcs` to `[build-system] requires`
- Replace `[tool.hatch.version] path = "src/livestream_list/__version__.py"` with `source = "vcs"`
- Add `[tool.hatch.build.hooks.vcs] version-file = "src/livestream_list/_version.py"`

### 2. Delete `src/livestream_list/__version__.py`

No longer needed — version comes from git tags.

### 3. Create `src/livestream_list/_version.py` (auto-generated, gitignored)

`hatch-vcs` generates this file at build/install time with `__version__` and `__version_tuple__`.

For dev environments before first install, provide a fallback.

### 4. Update `src/livestream_list/__init__.py`

Remove stale `__version__ = "0.1.0"`. Import from `_version.py` with fallback:

```python
try:
    from ._version import __version__
except ImportError:
    __version__ = "0.0.0.dev0"
```

### 5. Update all consumers

Change imports from `from ...__version__ import __version__` to `from ... import __version__` (reading from `__init__.py` re-export):

- `gui/app.py` — `from .. import __version__`
- `gui/dialogs/about.py` — `from ... import __version__`
- `gui/dialogs/export.py` — `from ... import __version__`

### 6. `.gitignore`

Add `src/livestream_list/_version.py`

### 7. No CI changes needed

- CI already derives version from tag for artifact naming
- `pip install -e .` in CI will generate `_version.py` from the tag
- Flatpak and PyInstaller builds unaffected

## Release Process (after)

```bash
git tag v1.7.2
git push --tags
# CI triggers on v* tag, builds with correct version
```

## Dev Version Behavior

Between tags, editable installs show versions like `1.7.2.dev3+gabcdef1` — useful for distinguishing dev builds from releases.
