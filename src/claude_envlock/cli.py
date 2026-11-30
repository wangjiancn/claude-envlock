"""Entry-point dispatcher. Every command in <root>/bin is the same shim; its name picks the action."""
import json
from pathlib import Path
import subprocess
import sys

from . import __version__, integrity
from .config import Config
from .launchers import open_web, run_cli
from .proxy import country_diagnostics, exit_trace, gate, timezone_mismatch

CLI_KINDS = {'claude': 'default', 'claude-npm': 'npm', 'claude-native': 'native'}
CHECK_USAGE = 'Usage: claude-check [--country] [--json]'
ENVLOCK_USAGE = """\
Usage: claude-envlock [command] [options]

Commands:
  setup [flags]          Interactive setup / reconfigure wizard
  check [--country] [--json]
                         Fast proxy, exit-IP, timezone, and drift check
  doctor [--country] [--json]
                         Deep diagnostics with actionable fix suggestions
  history [--type all|changes|decisions] [--limit N] [--json]
                         View configuration changes and gate decisions
  rollback [--check]     Restore original configuration

Run `claude-envlock` with no arguments in a terminal to open the interactive menu."""


def check(cfg, args):
    """Report everything preflight checks, without prompting. Exit 1 on any problem (script-friendly)."""
    allowed = {'--country', '--json'}
    if any(a not in allowed for a in args):
        raise ValueError(CHECK_USAGE)
    as_json = '--json' in args
    with_country = '--country' in args

    gate(cfg)
    report = {
        'proxy': cfg.proxy_url,
        'proxy_ok': True,
        'timezone': cfg.cli_timezone,
        'problems': [],
    }
    if not as_json:
        print('OK    proxy {} tunnels to claude.ai:443 with a valid TLS certificate'.format(cfg.proxy_url))
    problems = []
    try:
        trace = exit_trace(cfg)
    except Exception as exc:
        trace = None
        line = 'Could not read the exit IP via claude.ai ({})'.format(type(exc).__name__)
        if not as_json:
            print(('FAIL  ' if cfg.allowed_exit_ips else 'INFO  ') + line)
        if cfg.allowed_exit_ips:
            problems.append(line)
    if trace:
        report['exit_ip'] = trace['ip']
        report['exit_country'] = trace['loc']
        if not cfg.allowed_exit_ips:
            status = 'INFO ', 'allowlist not set'
            report['exit_ip_allowed'] = None
        elif cfg.exit_ip_allowed(trace['ip']):
            status = 'OK   ', 'allowed'
            report['exit_ip_allowed'] = True
        else:
            status = 'FAIL ', 'NOT in CLAUDE_ENVLOCK_ALLOWED_EXIT_IPS'
            report['exit_ip_allowed'] = False
            problems.append('exit IP not allowed')
        if not as_json:
            print('{} exit IP via claude.ai: {} ({}) - {}'.format(status[0], trace['ip'], trace['loc'], status[1]))
        mismatch = timezone_mismatch(cfg, trace)
        report['timezone_mismatch'] = mismatch
        if not as_json:
            print('WARN  ' + mismatch if mismatch else 'OK    timezone {} matches the exit country'.format(cfg.cli_timezone))
    drift = integrity.verify(cfg)
    report['drift'] = drift
    if not as_json:
        for item in drift:
            print('FAIL  ' + item)
        if not drift:
            print('OK    live config matches claude.env')
    if with_country:
        result = country_diagnostics(cfg)
        report['country_diagnostics'] = result
        if not as_json:
            print('INFO  third-party lookups (may route differently from Claude): '
                  + ', '.join('{}={}'.format(k, v) for k, v in result.items()))
    report['problems'] = problems + drift
    report['ok'] = not report['problems']
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    if problems or drift:
        raise RuntimeError('{} problem(s) found.'.format(len(problems) + len(drift)))


def _dispatch_envlock(root, args):
    if not args:
        if sys.stdin.isatty() and sys.stdout.isatty():
            from . import wizard
            return wizard.run_menu(root)
        print(ENVLOCK_USAGE)
        return 0
    sub, rest = args[0], args[1:]
    if sub in ('-h', '--help', 'help'):
        print(ENVLOCK_USAGE)
        return 0
    if sub in ('-V', '--version'):
        print('claude-envlock ' + __version__)
        return 0
    if sub == 'setup':
        from . import installer, wizard
        return wizard.run_setup(installer.parse_args(rest), root=root)
    if sub == 'check':
        check(Config.load(root), rest)
        return 0
    if sub == 'doctor':
        from . import doctor
        return doctor.main(root, rest)
    if sub == 'history':
        from . import history
        return history.main(root, rest)
    if sub == 'rollback':
        from .rollback import main as rollback
        return rollback(root, rest)
    raise ValueError('Unknown subcommand: {!r}. Run `claude-envlock --help`.'.format(sub))


def _alert(message):
    if sys.platform == 'darwin':
        script = 'display alert "Claude Envlock" message "{}" as critical'.format(message)
        subprocess.run(['/usr/bin/osascript', '-e', script],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(root, argv=None):
    argv = sys.argv if argv is None else argv
    name, args = Path(argv[0]).name, list(argv[1:])
    if name == 'claude-rollback':
        from .rollback import main as rollback
        return rollback(root, args)
    try:
        if name == 'claude-envlock':
            return _dispatch_envlock(root, args)
        cfg = Config.load(root)
        if name in ('claude-check', 'claude-gate'):
            check(cfg, args)
        elif name == 'claude-web':
            open_web(cfg, args)
        elif name == 'claude-ide-wrapper':
            run_cli(cfg, args, ide=True)
        elif name in CLI_KINDS:
            run_cli(cfg, args, CLI_KINDS[name])
        else:
            raise ValueError('Unknown entry point: ' + name)
    except Exception as exc:
        # Never print raw network errors or URLs: OAuth URLs can carry secrets.
        if isinstance(exc, (ValueError, RuntimeError)):
            message = str(exc)
        else:
            message = 'Proxy or configuration unavailable ({}); blocked. Run claude-check.'.format(
                type(exc).__name__)
        print('[claude-envlock] ' + message, file=sys.stderr)
        if name == 'claude-web' and not message.startswith('Blocked'):
            _alert('Proxy or launch check failed. Run claude-check in Terminal for details.')
        return 1
    return 0
