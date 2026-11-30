"""Deep environment diagnostics (`claude-envlock doctor` / `./install.sh doctor`).

Unlike `claude-check` (fast, script-friendly gate check), `doctor` inspects the full local setup:
deployment state, proxy & exit IP, timezone match, PATH/shim shadowing, shell env pollution,
original Claude CLI, dedicated Chrome lock state, VS Code + extension, config drift, and recent
blocked launches — with actionable fix hints for every WARN/FAIL item.
"""
import argparse
import json
import os
from pathlib import Path
import shutil

from . import history, integrity, takeover
from .common import DEFAULT_CHROME, DEFAULT_PORT, DEFAULT_TIMEZONE, manifest_path, short_path
from .config import Config, country_timezones
from .proxy import country_diagnostics, exit_trace, gate, timezone_mismatch

VSCODE_APPS = (
    Path('/Applications/Visual Studio Code.app'),
    Path.home() / 'Applications' / 'Visual Studio Code.app',
)


def _item(level, section, message, fix=None):
    data = {'level': level, 'section': section, 'message': message}
    if fix:
        data['fix'] = fix
    return data


def _find_cli_candidates(cfg, home, env):
    """Find usable original Claude binaries, excluding claude-envlock's own shims."""
    root_resolved = cfg.root.resolve()
    raw = list(cfg.cli_candidates) if cfg.cli_candidates else [
        '/opt/homebrew/bin/claude',
        '/usr/local/bin/claude',
        str(home / '.local' / 'bin' / 'claude'),
    ]
    path_val = env.get('PATH', '')
    for folder in path_val.split(os.pathsep):
        if folder:
            raw.append(str(Path(folder) / 'claude'))
    seen = set()
    found = []
    for item in raw:
        path = Path(item)
        if not path.is_file() or not os.access(str(path), os.X_OK):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if root_resolved in resolved.parents or str(resolved) in seen:
            continue
        seen.add(str(resolved))
        found.append(str(path))
    return found


def detect_vscode(home):
    """Return (app_path_or_None, settings_path, extension_dirs)."""
    app = next((p for p in VSCODE_APPS if p.exists()), None)
    settings = home / 'Library' / 'Application Support' / 'Code' / 'User' / 'settings.json'
    ext_root = home / '.vscode' / 'extensions'
    extensions = sorted(ext_root.glob('anthropic.claude-code-*')) if ext_root.is_dir() else []
    return app, settings, extensions


def run_diagnostics(root, home=None, env=None, port=None, timezone=None, include_country=False):
    """Run all diagnostic checks and return a structured report dict."""
    root = Path(root)
    home = Path(home or Path.home())
    env = dict(os.environ if env is None else env)
    items = []

    installed = (root / 'config.json').exists() and manifest_path(root).exists()
    cfg = None
    if installed:
        try:
            cfg = Config.load(root)
            items.append(_item('OK', 'install', 'Installed at {} (proxy {}, timezone {})'.format(
                short_path(root), cfg.proxy_url, cfg.cli_timezone)))
        except Exception as exc:
            items.append(_item('FAIL', 'install', 'Cannot load config.json ({})'.format(exc),
                               'Re-run ./install.sh -i or claude-envlock setup to repair config.'))
    else:
        items.append(_item('INFO', 'install',
                           'claude-envlock is not installed yet at {}; running pre-install checks.'
                           .format(short_path(root)),
                           'Run ./install.sh -i to complete interactive installation.'))
        try:
            cfg = Config(root=root, port=port or DEFAULT_PORT, cli_timezone=timezone or DEFAULT_TIMEZONE)
        except Exception as exc:
            items.append(_item('FAIL', 'install', 'Invalid diagnostic option: {}'.format(exc)))

    if cfg is not None:
        # 1. Proxy gate & exit IP
        proxy_ok = False
        try:
            gate(cfg)
            proxy_ok = True
            items.append(_item('OK', 'proxy',
                               'Proxy {} tunnels to claude.ai:443 with a valid TLS certificate'
                               .format(cfg.proxy_url)))
        except Exception as exc:
            items.append(_item('FAIL', 'proxy',
                               'Proxy gate failed on {} ({})'.format(cfg.proxy_url, exc),
                               'Start your local HTTP proxy on 127.0.0.1:{} or run `claude-envlock setup` '
                               'to change the port.'.format(cfg.port)))

        if proxy_ok:
            trace = None
            try:
                trace = exit_trace(cfg)
            except Exception as exc:
                level = 'FAIL' if cfg.allowed_exit_ips else 'WARN'
                items.append(_item(level, 'proxy',
                                   'Could not read exit IP via claude.ai ({})'.format(type(exc).__name__),
                                   'Verify your proxy routes https://claude.ai/cdn-cgi/trace cleanly.'))
            if trace:
                if not cfg.allowed_exit_ips:
                    items.append(_item('INFO', 'proxy',
                                       'Exit IP via claude.ai: {} ({}) - allowlist off'
                                       .format(trace['ip'], trace['loc'])))
                elif cfg.exit_ip_allowed(trace['ip']):
                    items.append(_item('OK', 'proxy',
                                       'Exit IP via claude.ai: {} ({}) - allowed'
                                       .format(trace['ip'], trace['loc'])))
                else:
                    items.append(_item('FAIL', 'proxy',
                                       'Exit IP {} ({}) is NOT in CLAUDE_ENVLOCK_ALLOWED_EXIT_IPS'
                                       .format(trace['ip'], trace['loc']),
                                       'Switch proxy node or update allowlist via `claude-envlock setup`.'))
                mismatch = timezone_mismatch(cfg, trace)
                if mismatch:
                    zones = []
                    try:
                        zones = country_timezones(trace['loc'])
                    except OSError:
                        pass
                    hint = ('Set timezone to {} via `claude-envlock setup` or switch proxy node.'
                            .format(zones[0]) if zones else 'Switch proxy node or update timezone.')
                    items.append(_item('WARN', 'timezone', mismatch, hint))
                else:
                    items.append(_item('OK', 'timezone',
                                       'Timezone {} matches exit country {}'.format(cfg.cli_timezone, trace['loc'])))

            if include_country:
                diag = country_diagnostics(cfg)
                summary = ', '.join('{}={}'.format(k, v) for k, v in diag.items())
                items.append(_item('INFO', 'proxy', 'Third-party country lookups: ' + summary))

        # 2. Local tools (Claude CLI, Chrome, VS Code)
        clis = _find_cli_candidates(cfg, home, env)
        if clis:
            items.append(_item('OK', 'tools', 'Original Claude CLI found: {}'.format(', '.join(short_path(p) for p in clis))))
        else:
            items.append(_item('FAIL', 'tools', 'No original Claude Code CLI found.',
                               'Run `./install.sh -i` (or `./install.sh --install-claude`) to install it via proxy.'))

        chrome_path = Path(cfg.chrome or DEFAULT_CHROME)
        if chrome_path.is_file() and os.access(str(chrome_path), os.X_OK):
            items.append(_item('OK', 'tools', 'Google Chrome found: {}'.format(short_path(chrome_path))))
        else:
            items.append(_item('WARN', 'tools', 'Google Chrome not found at {}'.format(short_path(chrome_path)),
                               'Install Google Chrome or set `--chrome` if you plan to use `claude-web`.'))

        lock = cfg.chrome_profile / 'SingletonLock'
        if lock.exists() or lock.is_symlink():
            items.append(_item('INFO', 'tools',
                               'Dedicated Chrome profile is currently running ({}).'.format(short_path(lock)),
                               'Quit Claude Envlock Chrome before changing proxy port or rolling back.'))

        vscode_app, vscode_settings, vscode_exts = detect_vscode(home)
        if vscode_app:
            ext_info = ('official Claude Code extension installed' if vscode_exts
                        else 'official Claude Code extension not detected')
            items.append(_item('OK', 'tools', 'VS Code found ({}); {}'.format(short_path(vscode_app), ext_info)))
        elif vscode_settings.exists():
            items.append(_item('INFO', 'tools', 'VS Code settings found at {}'.format(short_path(vscode_settings))))
        else:
            items.append(_item('INFO', 'tools', 'VS Code not detected (optional).'))

        # 3. Shell & PATH checks
        if installed:
            which_claude = shutil.which('claude', path=env.get('PATH', ''))
            expected_shim = str(cfg.bin_dir / 'claude')
            if which_claude and Path(which_claude).resolve() == Path(expected_shim).resolve():
                items.append(_item('OK', 'shell', '`claude` in PATH resolves to {}'.format(short_path(expected_shim))))
            else:
                items.append(_item('WARN', 'shell',
                                   '`claude` in PATH resolves to {} (expected {})'
                                   .format(which_claude or 'nothing', short_path(expected_shim)),
                                   'Open a new terminal or run `source ~/.zshrc` so ~/.claude-env/bin comes first.'))

        if env.get('ALL_PROXY') or env.get('all_proxy'):
            items.append(_item('WARN', 'shell',
                               'Current shell defines ALL_PROXY; launchers unset it, but other tools may use SOCKS.',
                               'Consider unsetting ALL_PROXY in your shell profile if unintended.'))
        for var in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            val = env.get(var)
            if val and val != cfg.proxy_url:
                items.append(_item('WARN', 'shell',
                                   'Shell {}={} differs from envlock proxy {}'.format(var, val, cfg.proxy_url),
                                   'Launchers override this for Claude; run `source ~/.claude-env/claude.env` to align shell.'))
                break

        # 4. Integrity & recent decisions (installed only)
        if installed:
            mpath = manifest_path(root)
            takeovers = {}
            try:
                takeovers = json.loads(mpath.read_text()).get('takeovers') or {}
            except (OSError, ValueError):
                pass
            if cfg.takeover or takeovers:
                t_problems = takeover.verify_takeovers(root)
                if t_problems:
                    for prob in t_problems:
                        items.append(_item('FAIL', 'takeover', prob,
                                           'Run `claude-envlock setup` or `./install.sh --takeover` to restore.'))
                elif takeovers:
                    items.append(_item('OK', 'takeover',
                                       'In-place takeover active for: {}'.format(
                                           ', '.join(short_path(p) for p in takeovers))))

            drift = integrity.verify(cfg, home=home)
            if not drift:
                items.append(_item('OK', 'integrity', 'Live configuration matches claude.env'))
            else:
                for problem in drift:
                    fix = ('Run `claude-envlock setup` or `./install.sh` to apply claude.env.'
                           if 'claude.env' in problem else 'Run `./install.sh` to reconcile managed files.')
                    items.append(_item('FAIL', 'integrity', problem, fix))

            recent = history.load_entries(root, kind='decisions', limit=5)
            blocked = [r for r in recent if r.get('decision') in ('blocked', 'blocked-by-policy')]
            if blocked:
                items.append(_item('INFO', 'history',
                                   '{} recent blocked launch(es) in decisions.log (latest: {}).'
                                   .format(len(blocked), blocked[0].get('time', '?')),
                                   'Run `claude-envlock history --decisions` to inspect details.'))

    counts = {'OK': 0, 'WARN': 0, 'FAIL': 0, 'INFO': 0}
    for item in items:
        counts[item['level']] = counts.get(item['level'], 0) + 1
    return {'installed': installed, 'counts': counts, 'items': items}


def format_report(report):
    lines = []
    for item in report['items']:
        lines.append('{:<5} [{}] {}'.format(item['level'], item['section'], item['message']))
        if item.get('fix') and item['level'] in ('FAIL', 'WARN'):
            lines.append('      -> Fix: {}'.format(item['fix']))
    c = report['counts']
    lines.append('')
    lines.append('Summary: {} ok, {} warning(s), {} failure(s), {} info'
                 .format(c['OK'], c['WARN'], c['FAIL'], c['INFO']))
    return lines


def parse_args(argv):
    ap = argparse.ArgumentParser(prog='claude-envlock doctor',
                                 description='Run deep diagnostics on proxy, tools, shell, and config integrity.')
    ap.add_argument('--country', action='store_true',
                    help='include third-party country lookups (diagnostic only)')
    ap.add_argument('--port', type=int, help='proxy port to probe when not yet installed')
    ap.add_argument('--timezone', help='timezone to validate when not yet installed')
    ap.add_argument('--json', action='store_true', dest='as_json', help='output report as JSON')
    return ap.parse_args(argv)


def main(root, args=None, home=None, env=None):
    try:
        parsed = parse_args(list(args or ()))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    report = run_diagnostics(root, home=home, env=env, port=parsed.port,
                             timezone=parsed.timezone, include_country=parsed.country)
    if parsed.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for line in format_report(report):
            print(line)
    return 1 if report['counts']['FAIL'] > 0 else 0
