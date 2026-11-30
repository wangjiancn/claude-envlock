"""Interactive setup wizard and top-level menu (zero third-party dependencies).

Supports:
- Fresh install: guided step-by-step flow with live proxy/exit-IP/timezone validation.
- Existing install: summary table + numbered single-field edit menu.
- Top-level `claude-envlock` menu when invoked with no arguments in a TTY.
"""
import argparse
import concurrent.futures
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from . import doctor, envfile, history
from .common import DEFAULT_CHROME, DEFAULT_PORT, DEFAULT_TIMEZONE, LOOPBACK, manifest_path, short_path
from .config import Config, MISMATCH_POLICIES, country_timezones, validate_networks, validate_timezone
from .proxy import exit_trace, gate, mask_ip, timezone_mismatch

COMMON_PROXY_PORTS = (
    (7890, 'Clash / Mihomo'),
    (7897, 'Clash Verge'),
    (6152, 'Surge'),
    (1087, 'ShadowsocksX-NG / V2RayU'),
    (10809, 'v2rayN'),
    (8118, 'Privoxy'),
    (20171, 'v2rayA'),
    (8888, 'Local proxy'),
    (8080, 'Local proxy'),
    (9090, 'Local proxy'),
)
PORT_SCAN_TIMEOUT = 0.2


class Cancelled(Exception):
    """Raised when the user cancels the interactive session (q / Ctrl-C / EOF)."""


class PromptIO:
    """Line-oriented terminal I/O supporting /dev/tty fallback and test stream injection."""

    def __init__(self, in_stream=None, out_stream=None, owns_stream=False):
        self.in_stream = in_stream
        self.out_stream = out_stream
        self._owns_stream = owns_stream

    @classmethod
    def open_terminal(cls):
        if sys.stdin.isatty() and sys.stdout.isatty():
            return cls(sys.stdin, sys.stdout, owns_stream=False)
        try:
            tty = open('/dev/tty', 'r+', encoding='utf-8', errors='replace')
            return cls(tty, tty, owns_stream=True)
        except OSError as exc:
            raise RuntimeError(
                'Interactive mode requires a terminal (TTY). Run without -i for non-interactive install.'
            ) from exc

    def close(self):
        if self._owns_stream and self.in_stream is not None:
            try:
                self.in_stream.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def write(self, text=''):
        self.out_stream.write(text + '\n')
        self.out_stream.flush()

    def ask(self, prompt, default=None):
        suffix = ' [{}]'.format(default) if default is not None and default != '' else ''
        self.out_stream.write('{}{}: '.format(prompt, suffix))
        self.out_stream.flush()
        try:
            line = self.in_stream.readline()
        except KeyboardInterrupt as exc:
            self.write('')
            raise Cancelled() from exc
        if line == '':
            self.write('')
            raise Cancelled()
        value = line.strip()
        if value == '' and default is not None:
            return str(default)
        return value

    def confirm(self, prompt, default=False):
        hint = '[Y/n]' if default else '[y/N]'
        answer = self.ask('{} {}'.format(prompt, hint), default='')
        if not answer:
            return default
        return answer.lower() in ('y', 'yes')


def detect_macos_proxy_port():
    """Best-effort read of loopback HTTP(S) proxy port from macOS scutil --proxy."""
    if sys.platform != 'darwin':
        return None
    try:
        res = subprocess.run(['/usr/sbin/scutil', '--proxy'], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    text = res.stdout
    for enable_key, host_key, port_key in (
        ('HTTPEnable', 'HTTPProxy', 'HTTPPort'),
        ('HTTPSEnable', 'HTTPSProxy', 'HTTPSPort'),
    ):
        enabled = re.search(r'\b{}\s*:\s*1\b'.format(enable_key), text)
        host = re.search(r'\b{}\s*:\s*(\S+)'.format(host_key), text)
        port = re.search(r'\b{}\s*:\s*(\d+)'.format(port_key), text)
        if enabled and host and port and host.group(1) in ('127.0.0.1', 'localhost'):
            num = int(port.group(1))
            if 1 <= num <= 65535:
                return num
    return None


def is_local_port_open(port, timeout=PORT_SCAN_TIMEOUT):
    """Fast loopback TCP reachability check for candidate proxy ports."""
    try:
        with socket.create_connection((LOOPBACK, port), timeout=timeout):
            return True
    except OSError:
        return False


def discover_active_ports(extra_ports=(), system_port=None, check_port_fn=None):
    """Concurrently probe common local proxy ports and return [(port, label), ...] for live ones."""
    checker = check_port_fn or is_local_port_open
    labels = dict(COMMON_PROXY_PORTS)
    ordered = []
    seen = set()

    def _add(port, label=None):
        if port is None or port in seen or not (1 <= int(port) <= 65535):
            return
        seen.add(port)
        text = label or labels.get(port, 'Local proxy')
        ordered.append((int(port), text))

    if system_port:
        base = labels.get(system_port)
        _add(system_port, 'system proxy ({})'.format(base) if base else 'system proxy')
    for p in extra_ports:
        _add(p)
    for p, label in COMMON_PROXY_PORTS:
        _add(p, label)

    if not ordered:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(ordered), 12)) as pool:
        futures = [(port, label, pool.submit(checker, port)) for port, label in ordered]
        alive = []
        for port, label, fut in futures:
            try:
                if fut.result():
                    alive.append((port, label))
            except Exception:
                pass
    return alive


def default_probe(root, port):
    """Check proxy gate and exit trace for `port`. Returns (ok, trace_or_None, error_msg)."""
    cfg = Config(root=Path(root), port=port)
    try:
        gate(cfg)
    except Exception as exc:
        return False, None, str(exc)
    try:
        trace = exit_trace(cfg)
    except Exception as exc:
        return True, None, 'Could not read exit IP via claude.ai ({})'.format(type(exc).__name__)
    return True, trace, None


def _prompt_port(io, root, current_port, probe_fn, system_port=None, discover_ports_fn=None):
    discover = discover_ports_fn or discover_active_ports
    alive = discover(extra_ports=(current_port,), system_port=system_port)
    if alive:
        io.write('Detected active local ports:')
        for idx, (port, label) in enumerate(alive, 1):
            marker = ' *' if port == current_port else ''
            io.write('  [{}] {} ({}){}'.format(idx, port, label, marker))
        default_idx = next((idx for idx, (p, _) in enumerate(alive, 1) if p == current_port), 1)
        prompt_text = 'Select port index [1-{}] or enter port number'.format(len(alive))
        default_input = str(default_idx)
    else:
        if system_port and system_port != current_port:
            io.write('Detected system loopback HTTP proxy port: {}'.format(system_port))
        prompt_text = 'Local HTTP proxy port (127.0.0.1)'
        default_input = str(current_port)

    while True:
        raw = io.ask(prompt_text, default=default_input)
        if raw.lower() == 'q':
            raise Cancelled()
        if not raw.isdigit():
            io.write('  ! Please enter a valid index or port number (1-65535).')
            continue
        num = int(raw)
        if alive and 1 <= num <= len(alive):
            port = alive[num - 1][0]
        elif 1 <= num <= 65535:
            port = num
        else:
            io.write('  ! Port must be an integer between 1 and 65535.')
            continue
        ok, trace, err = probe_fn(root, port)
        if not ok:
            io.write('  ! Proxy check failed on 127.0.0.1:{}: {}'.format(port, err))
            if io.confirm('  Retry or enter another port?', default=True):
                default_input = str(port)
                continue
            raise Cancelled()
        io.write('  OK 127.0.0.1:{} -> CONNECT claude.ai:443 + TLS verified'.format(port))
        if trace:
            io.write('  OK claude.ai exit IP: {} ({})'.format(mask_ip(trace['ip']), trace['loc']))
        elif err:
            io.write('  WARN {}'.format(err))
        return port, trace


def _prompt_timezone(io, current_tz, trace):
    zones = []
    if trace and trace.get('loc'):
        try:
            zones = country_timezones(trace['loc'])
        except OSError:
            zones = []
    if zones:
        if current_tz in zones:
            suggested = current_tz
        elif len(zones) == 1:
            suggested = zones[0]
        else:
            suggested = zones[0]
            io.write('Available IANA timezones for {}:'.format(trace['loc']))
            shown = zones[:10]
            for idx, z in enumerate(shown, 1):
                io.write('  [{}] {}'.format(idx, z))
            if len(zones) > 10:
                io.write('  ... ({} total; you can type any IANA zone)'.format(len(zones)))
    else:
        suggested = current_tz or DEFAULT_TIMEZONE

    while True:
        raw = io.ask('Claude process timezone (TZ)', default=suggested)
        if raw.lower() == 'q':
            raise Cancelled()
        if zones and raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= min(len(zones), 10):
                raw = zones[idx - 1]
        try:
            tz = validate_timezone(raw)
        except ValueError as exc:
            io.write('  ! {}'.format(exc))
            continue
        if zones and tz not in zones:
            io.write('  ! {} does not match exit country {} (expected: {}).'
                     .format(tz, trace['loc'], ', '.join(zones[:5])))
            if not io.confirm('  Keep {} anyway? (will use --skip-timezone-check)'.format(tz), default=False):
                continue
            return tz, True
        return tz, False


def _prompt_exit_ips(io, current_ips, trace=None):
    current_str = ' '.join(current_ips) if current_ips else 'off'
    hint = 'space-separated IP/CIDR, or "off" to disable'
    if trace:
        hint += '; current exit: {}'.format(trace['ip'])
    while True:
        raw = io.ask('Exit-IP allowlist ({})'.format(hint), default=current_str)
        if raw.lower() == 'q':
            raise Cancelled()
        if raw.lower() in ('off', 'none', 'clear', '-'):
            return ()
        items = tuple(x for x in raw.replace(',', ' ').split() if x)
        try:
            validate_networks(items)
        except ValueError as exc:
            io.write('  ! {}'.format(exc))
            continue
        return items


def _prompt_on_mismatch(io, current_policy):
    while True:
        raw = io.ask('On drift or disallowed exit IP (prompt/block)', default=current_policy)
        if raw.lower() == 'q':
            raise Cancelled()
        if raw in MISMATCH_POLICIES:
            return raw
        io.write('  ! Must be "prompt" or "block".')


def _prompt_cli(io, home, root, current_claude, installer_mod):
    candidates, _ = installer_mod.cli_candidates(current_claude, home)
    found = installer_mod.usable_cli(candidates, root)
    if found:
        io.write('  OK Claude Code CLI: {}'.format(short_path(found[0])))
        return current_claude, None

    io.write('Claude Code CLI: not found in standard locations.')
    io.write('  [1] Enter path to an existing claude binary')
    io.write('  [2] Install official Claude Code (stable) through the verified proxy')
    io.write('  [q] Quit')
    while True:
        choice = io.ask('Select', default='q').lower()
        if choice == 'q':
            raise Cancelled()
        if choice == '2':
            return None, 'stable'
        if choice == '1':
            path_str = io.ask('Path to claude executable')
            p = Path(path_str).expanduser()
            if p.is_file() and os.access(str(p), os.X_OK):
                return [str(p.absolute())], None
            io.write('  ! Not an executable file: {}'.format(path_str))
        else:
            io.write('  ! Please choose 1, 2, or q.')


def _check_chrome_lock(io, root, old_port, new_port):
    if old_port is None or old_port == new_port:
        return
    lock = Path(root) / 'chrome-profile' / 'SingletonLock'
    while lock.exists() or lock.is_symlink():
        io.write('  ! Dedicated Chrome is running (port changed {} -> {}). Quit it before continuing.'
                 .format(old_port, new_port))
        ans = io.ask('Press Enter to re-check, or type q to quit', default='')
        if ans.lower() == 'q':
            raise Cancelled()


def _format_equivalent_command(settings, install_claude=None, skip_tz=False, claude=None):
    parts = ['./install.sh', '--port', str(settings['port']), '--timezone', settings['cli_timezone']]
    if settings['allowed_exit_ips']:
        parts += ['--exit-ips', '"{}"'.format(' '.join(settings['allowed_exit_ips']))]
    if settings['on_mismatch'] != 'prompt':
        parts += ['--on-mismatch', settings['on_mismatch']]
    if settings.get('takeover'):
        parts += ['--takeover']
    if install_claude:
        parts += ['--install-claude'] if install_claude == 'stable' else ['--install-claude', install_claude]
    if skip_tz:
        parts += ['--skip-timezone-check']
    if claude:
        for path in claude:
            parts += ['--claude', path]
    return ' '.join(parts)


def _show_tools_summary(io, home, chrome):
    chrome_path = Path(chrome or DEFAULT_CHROME)
    if chrome_path.is_file() and os.access(str(chrome_path), os.X_OK):
        io.write('  OK Chrome: {}'.format(short_path(chrome_path)))
    else:
        io.write('  WARN Chrome not found at {} (claude-web optional)'.format(short_path(chrome_path)))
    vscode_app, _, vscode_exts = doctor.detect_vscode(home)
    if vscode_app:
        ext = 'with official Claude Code extension' if vscode_exts else 'Claude Code extension not detected'
        io.write('  OK VS Code: {} ({})'.format(short_path(vscode_app), ext))
    else:
        io.write('  INFO VS Code not detected (optional)')


def run_setup(args, home=None, root=None, io=None, probe_fn=None, system_port=None, discover_ports_fn=None):
    """Interactive install / reconfigure wizard. Shares validation and Plan.apply() with installer.run()."""
    from . import installer as installer_mod

    home = Path(home or Path.home())
    root = Path(root or installer_mod.default_root()).resolve()
    probe = probe_fn or default_probe

    opened = io is None
    stream = PromptIO.open_terminal() if opened else io
    try:
        previous = installer_mod.load_previous_config(root)
        env_path = root / envfile.FILENAME
        settings, _ = installer_mod.resolve_settings(args, env_path, previous)
        installed = previous is not None and manifest_path(root).exists()

        install_claude_channel = args.install_claude
        explicit_claude = list(args.claude) if args.claude else None
        skip_tz = bool(args.skip_timezone_check)
        trace = None

        if not installed:
            stream.write('claude-envlock - Interactive First-Time Setup')
            stream.write('Target directory: {}'.format(short_path(root)))
            stream.write('')
            sys_port = detect_macos_proxy_port() if system_port is None else system_port
            initial_port = settings['port']
            if args.port is None and sys_port and not env_path.exists():
                initial_port = sys_port
            port, trace = _prompt_port(stream, root, initial_port, probe,
                                       system_port=sys_port, discover_ports_fn=discover_ports_fn)
            settings['port'] = port

            tz, skip_tz_choice = _prompt_timezone(stream, settings['cli_timezone'], trace)
            settings['cli_timezone'] = tz
            skip_tz = skip_tz or skip_tz_choice

            settings['allowed_exit_ips'] = _prompt_exit_ips(stream, settings['allowed_exit_ips'], trace=trace)
            settings['on_mismatch'] = _prompt_on_mismatch(stream, settings['on_mismatch'])
            explicit_claude, install_claude_channel = _prompt_cli(
                stream, home, root, explicit_claude, installer_mod)
            settings['takeover'] = stream.confirm(
                'Replace native claude link in place (intercepts non-login shells & `claude update`)?',
                default=bool(settings.get('takeover', False)),
            )
            _show_tools_summary(stream, home, args.chrome)
        else:
            stream.write('claude-envlock - Interactive Configuration')
            stream.write('Source of truth: {}'.format(short_path(env_path)))
            stream.write('')
            while True:
                def _fmt_diff(label, old_val, new_val):
                    return '{} -> {}'.format(old_val, new_val) if old_val != new_val else str(new_val)

                old_ips = ' '.join(previous.allowed_exit_ips) or 'off'
                new_ips = ' '.join(settings['allowed_exit_ips']) or 'off'
                old_to = 'on' if previous.takeover else 'off'
                new_to = 'on' if settings.get('takeover') else 'off'
                stream.write('Current settings:')
                stream.write('  [1] Proxy port       : {}'.format(_fmt_diff('port', previous.port, settings['port'])))
                stream.write('  [2] Claude timezone  : {}'.format(_fmt_diff('tz', previous.cli_timezone, settings['cli_timezone'])))
                stream.write('  [3] Exit-IP allowlist: {}'.format(_fmt_diff('ips', old_ips, new_ips)))
                stream.write('  [4] On mismatch      : {}'.format(_fmt_diff('mm', previous.on_mismatch, settings['on_mismatch'])))
                stream.write('  [5] In-place takeover: {}'.format(_fmt_diff('to', old_to, new_to)))
                stream.write('  [6] Apply & verify')
                stream.write('  [q] Quit without writing')
                choice = stream.ask('Choose an option', default='6').lower()
                if choice == 'q':
                    raise Cancelled()
                if choice == '1':
                    sys_port = detect_macos_proxy_port() if system_port is None else system_port
                    port, trace = _prompt_port(stream, root, settings['port'], probe,
                                               system_port=sys_port, discover_ports_fn=discover_ports_fn)
                    _check_chrome_lock(stream, root, previous.port, port)
                    settings['port'] = port
                elif choice == '2':
                    if trace is None:
                        _, trace, _ = probe(root, settings['port'])
                    tz, skip_tz_choice = _prompt_timezone(stream, settings['cli_timezone'], trace)
                    settings['cli_timezone'] = tz
                    skip_tz = skip_tz or skip_tz_choice
                elif choice == '3':
                    settings['allowed_exit_ips'] = _prompt_exit_ips(stream, settings['allowed_exit_ips'], trace=trace)
                elif choice == '4':
                    settings['on_mismatch'] = _prompt_on_mismatch(stream, settings['on_mismatch'])
                elif choice == '5':
                    settings['takeover'] = stream.confirm(
                        'Enable in-place takeover of native claude links?',
                        default=bool(settings.get('takeover', False)),
                    )
                elif choice == '6':
                    _check_chrome_lock(stream, root, previous.port, settings['port'])
                    break
                else:
                    stream.write('  ! Please select 1-6 or q.')
                stream.write('')

        # Build updated Namespace for installer.run()
        final_args = argparse.Namespace(
            port=settings['port'],
            timezone=settings['cli_timezone'],
            skip_timezone_check=skip_tz,
            exit_ips=' '.join(settings['allowed_exit_ips']),
            on_mismatch=settings['on_mismatch'],
            takeover=bool(settings.get('takeover', False)),
            install_claude=install_claude_channel,
            claude=explicit_claude,
            chrome=args.chrome,
            app_dir=args.app_dir,
            merge_unmanaged_settings=False,
            dry_run=args.dry_run,
            interactive=False,
        )

        equiv = _format_equivalent_command(settings, install_claude=install_claude_channel,
                                           skip_tz=skip_tz, claude=explicit_claude)
        stream.write('')
        stream.write('Equivalent non-interactive command:')
        stream.write('  ' + equiv)

        def confirm_apply(summary_lines):
            stream.write('')
            stream.write('Plan summary:')
            for line in summary_lines:
                stream.write('  ' + line)
            if args.dry_run:
                return False
            if not stream.confirm('Apply these changes?', default=False):
                raise Cancelled()
            return True

        return installer_mod.run(final_args, home=home, root=root, confirm_fn=confirm_apply)
    except Cancelled:
        stream.write('Cancelled. No changes were written.')
        return 0
    finally:
        if opened:
            stream.close()


def run_menu(root, home=None, io=None):
    """Top-level interactive menu for `claude-envlock` with no subcommand."""
    from . import cli, installer as installer_mod, rollback

    opened = io is None
    stream = PromptIO.open_terminal() if opened else io
    try:
        while True:
            stream.write('')
            stream.write('claude-envlock console ({})'.format(short_path(root)))
            stream.write('  [1] Setup / modify configuration (setup)')
            stream.write('  [2] Quick gate check (check)')
            stream.write('  [3] Deep diagnostics (doctor)')
            stream.write('  [4] View audit history (history)')
            stream.write('  [5] Rollback / uninstall (rollback)')
            stream.write('  [q] Quit')
            choice = stream.ask('Select', default='q').lower()
            if choice == 'q':
                return 0
            if choice == '1':
                args = installer_mod.parse_args([])
                run_setup(args, home=home, root=root, io=stream)
            elif choice == '2':
                try:
                    cfg = Config.load(root)
                    cli.check(cfg, [])
                except Exception as exc:
                    stream.write('[claude-envlock] {}'.format(exc))
            elif choice == '3':
                doctor.main(root, [], home=home)
            elif choice == '4':
                history.main(root, [])
            elif choice == '5':
                if stream.confirm('Run rollback pre-check first?', default=True):
                    rollback.main(root, ['--check'])
                if stream.confirm('Proceed with actual rollback?', default=False):
                    rollback.main(root, [])
            else:
                stream.write('  ! Please select 1-5 or q.')
    except Cancelled:
        return 0
    finally:
        if opened:
            stream.close()
