"""In-place takeover of native `claude` entry points (symlinks or binaries).

Replaces original entry points (e.g. ~/.local/bin/claude, /opt/homebrew/bin/claude) with a symlink
to <root>/bin/claude so that even non-login shells, unit tests, or hardcoded paths go through the
claude-envlock gate. Original targets are recorded in manifest.json for lossless rollback, and
`claude update` automatically re-applies takeover when the official updater overwrites the link.
"""
import json
import os
from pathlib import Path

from .common import atomic_write, manifest_path, sha256, short_path

HIDDEN_SUFFIX = '.claude-envlock-real'


def is_our_shim_link(path, root):
    """True if `path` is a symlink pointing to <root>/bin/claude."""
    path = Path(path)
    if not path.is_symlink():
        return False
    shim = (Path(root).resolve() / 'bin' / 'claude').resolve()
    try:
        return path.resolve() == shim
    except OSError:
        return False


def _atomic_symlink(target, link_path):
    """Atomically create or replace `link_path` with a symlink to `target`."""
    link_path = Path(link_path)
    tmp = link_path.with_name(link_path.name + '.claude-envlock-link-tmp')
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(str(target), str(tmp))
    try:
        os.replace(str(tmp), str(link_path))
    except Exception:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        raise


def plan_takeover(candidates, root, existing_takeovers=None):
    """Inspect candidate CLI paths and return (new_candidates, takeover_records).

    Does not touch the filesystem; `apply_takeovers()` performs the actual link replacement.
    """
    root = Path(root).resolve()
    existing = dict(existing_takeovers or {})
    records = {}
    resolved_candidates = []

    for raw in candidates:
        path = Path(raw)
        key = str(path)

        # Already taken over by us in a previous run: keep the recorded real target.
        if key in existing and is_our_shim_link(path, root):
            rec = dict(existing[key])
            real = Path(rec['real_target'])
            if real.is_file() and os.access(str(real), os.X_OK):
                records[key] = rec
                resolved_candidates.append(str(real))
                continue

        if not (path.exists() or path.is_symlink()):
            resolved_candidates.append(key)
            continue

        if is_our_shim_link(path, root):
            # Our shim link exists without a manifest record: skip to avoid recursion.
            continue

        if path.is_symlink():
            try:
                real = path.resolve()
            except OSError:
                resolved_candidates.append(key)
                continue
            if root in real.parents or real == root:
                continue
            if not (real.is_file() and os.access(str(real), os.X_OK)):
                resolved_candidates.append(key)
                continue
            records[key] = {
                'kind': 'symlink',
                'original_link': os.readlink(str(path)),
                'real_target': str(real),
            }
            resolved_candidates.append(str(real))
        elif path.is_file() and os.access(str(path), os.X_OK):
            hidden = path.with_name(path.name + HIDDEN_SUFFIX)
            records[key] = {
                'kind': 'file',
                'hidden_path': str(hidden),
                'real_target': str(hidden),
            }
            resolved_candidates.append(str(hidden))
        else:
            resolved_candidates.append(key)

    return resolved_candidates, records


def apply_takeovers(records, root):
    """Replace each recorded native entry point with a symlink to <root>/bin/claude."""
    root = Path(root).resolve()
    shim = root / 'bin' / 'claude'
    applied = []
    for link_str, rec in records.items():
        link_path = Path(link_str)
        if is_our_shim_link(link_path, root):
            continue
        if rec['kind'] == 'file':
            hidden = Path(rec['hidden_path'])
            if link_path.exists() and not link_path.is_symlink():
                os.replace(str(link_path), str(hidden))
        _atomic_symlink(shim, link_path)
        applied.append(link_str)
    return applied


def restore_takeovers(records, root):
    """Undo in-place takeovers during rollback or when disabling takeover."""
    root = Path(root).resolve()
    restored = []
    for link_str, rec in records.items():
        link_path = Path(link_str)
        if not is_our_shim_link(link_path, root):
            continue
        if rec['kind'] == 'symlink':
            _atomic_symlink(rec['original_link'], link_path)
            restored.append(link_str)
        elif rec['kind'] == 'file':
            hidden = Path(rec['hidden_path'])
            if hidden.is_file():
                os.replace(str(hidden), str(link_path))
                restored.append(link_str)
            else:
                link_path.unlink()
                restored.append(link_str)
    return restored


def verify_takeovers(root):
    """Return human-readable drift messages for any takeover link that was overwritten."""
    root = Path(root).resolve()
    mpath = manifest_path(root)
    if not mpath.exists():
        return []
    try:
        manifest = json.loads(mpath.read_text())
    except (OSError, ValueError):
        return []
    records = manifest.get('takeovers') or {}
    problems = []
    for link_str, rec in records.items():
        link_path = Path(link_str)
        if not is_our_shim_link(link_path, root):
            problems.append(
                'Takeover link overwritten: {} (run `claude-envlock setup` or `./install.sh --takeover`)'
                .format(short_path(link_path))
            )
        elif not Path(rec['real_target']).is_file():
            problems.append(
                'Takeover target missing: {} (run `claude-envlock setup` or `./install.sh --takeover`)'
                .format(short_path(rec['real_target']))
            )
    return problems


def rewrap_after_update(cfg):
    """After `claude update`, detect overwritten native links and re-apply takeover + update config/manifest.

    Returns a list of (link_path, new_real_target) tuples that were re-wrapped.
    """
    from . import __version__, history

    root = cfg.root.resolve()
    mpath = manifest_path(root)
    if not mpath.exists():
        return []
    manifest = json.loads(mpath.read_text())
    takeovers = dict(manifest.get('takeovers') or {})
    if not takeovers:
        return []

    shim = root / 'bin' / 'claude'
    rewrapped = []
    target_map = {}  # old_real_target -> new_real_target

    for link_str, rec in list(takeovers.items()):
        link_path = Path(link_str)
        if is_our_shim_link(link_path, root):
            continue
        if not (link_path.exists() or link_path.is_symlink()):
            continue
        old_target = rec['real_target']
        if link_path.is_symlink():
            new_real = str(link_path.resolve())
            if root in Path(new_real).parents or Path(new_real) == root:
                continue
            new_rec = {
                'kind': 'symlink',
                'original_link': os.readlink(str(link_path)),
                'real_target': new_real,
            }
        elif link_path.is_file() and os.access(str(link_path), os.X_OK):
            hidden = link_path.with_name(link_path.name + HIDDEN_SUFFIX)
            os.replace(str(link_path), str(hidden))
            new_real = str(hidden)
            new_rec = {
                'kind': 'file',
                'hidden_path': new_real,
                'real_target': new_real,
            }
        else:
            continue

        _atomic_symlink(shim, link_path)
        takeovers[link_str] = new_rec
        target_map[old_target] = new_real
        rewrapped.append((link_str, new_real))

    if not rewrapped:
        return []

    # Update config.json cli_candidates & cli_variants with the new version paths, plus its manifest sha256.
    cfg_path = root / 'config.json'
    if cfg_path.exists():
        data = json.loads(cfg_path.read_text())
        data['cli_candidates'] = [target_map.get(p, p) for p in data.get('cli_candidates', ())]
        if isinstance(data.get('cli_variants'), dict):
            data['cli_variants'] = {k: target_map.get(v, v) for k, v in data['cli_variants'].items()}
        new_cfg_bytes = (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode()
        atomic_write(cfg_path, new_cfg_bytes, 0o600)
        cfg_rec = manifest.get('files', {}).get(str(cfg_path))
        if cfg_rec is not None:
            cfg_rec['installed_sha256'] = sha256(new_cfg_bytes)

    manifest['takeovers'] = takeovers
    atomic_write(mpath, (json.dumps(manifest, indent=2) + '\n').encode(), 0o600)
    history.record_change(
        root,
        're-takeover',
        __version__,
        files_updated=len(rewrapped),
        note='re-wrapped after claude update: ' + ', '.join(short_path(p) for p, _ in rewrapped),
    )
    return rewrapped
