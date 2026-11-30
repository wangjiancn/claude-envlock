"""Unit tests for history, doctor, interactive wizard, and the unified `claude-envlock` CLI."""
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from claude_envlock import cli, doctor, history, installer, integrity, launchers, prompt, takeover, wizard

from .support import IsolatedHome, REPO, make_config, write_executable


class HistoryTests(unittest.TestCase):
    def test_install_apply_and_rollback_record_changes_without_leaking_extra_values(self):
        with IsolatedHome() as h:
            res = h.install('--port', '7890', '--timezone', 'Asia/Jakarta')
            self.assertEqual(res.returncode, 0, res.stderr)

            env_file = h.root / 'claude.env'
            env_file.write_text(env_file.read_text() + 'export SECRET_TOKEN="super-secret-value"\n')
            res2 = h.install('--port', '6152', '--timezone', 'Asia/Tokyo')
            self.assertEqual(res2.returncode, 0, res2.stderr)

            self.assertEqual(h.rollback().returncode, 0)

            hist_path = h.root / history.HISTORY_FILE
            self.assertTrue(hist_path.exists())
            self.assertEqual(oct(hist_path.stat().st_mode & 0o777), '0o600')
            raw_text = hist_path.read_text()
            self.assertNotIn('super-secret-value', raw_text)
            self.assertIn('SECRET_TOKEN', raw_text)

            entries = history.load_entries(h.root, kind='changes', limit=10)
            actions = [e['action'] for e in entries]
            self.assertEqual(actions, ['rollback', 'apply', 'install'])
            apply_entry = entries[1]
            self.assertEqual(apply_entry['changes']['port'], {'from': 7890, 'to': 6152})
            self.assertEqual(apply_entry['changes']['extra_env'], {'added': ['SECRET_TOKEN']})

    def test_merges_decisions_and_changes_and_supports_filters(self):
        with IsolatedHome() as h:
            h.root.mkdir(parents=True)
            history.record_change(h.root, 'install', '1.0.0', changes={'port': 7890}, files_updated=3)
            prompt.record(h.root, ['claude.env modified'], 'blocked', {'launcher': 'claude', 'parent': 'zsh'})

            all_entries = history.load_entries(h.root, kind='all', limit=10)
            self.assertEqual(len(all_entries), 2)
            self.assertEqual(len(history.load_entries(h.root, kind='changes', limit=10)), 1)
            self.assertEqual(len(history.load_entries(h.root, kind='decisions', limit=10)), 1)

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                code = history.main(h.root, ['--json', '--limit', '1'])
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(len(parsed), 1)
            self.assertIn(parsed[0]['source'], ('change', 'decision'))


class DoctorTests(unittest.TestCase):
    def test_preinstall_doctor_reports_not_installed_and_checks_proxy(self):
        with IsolatedHome() as h:
            with mock.patch('claude_envlock.doctor.gate', return_value=None), \
                 mock.patch('claude_envlock.doctor.exit_trace', return_value={'ip': '203.0.113.10', 'loc': 'ID'}):
                report = doctor.run_diagnostics(
                    h.root, home=h.home, env={'PATH': str(h.claude.parent)},
                    port=7890, timezone='Asia/Jakarta',
                )
            self.assertFalse(report['installed'])
            self.assertEqual(report['counts']['FAIL'], 0)
            self.assertTrue(any('not installed yet' in i['message'] for i in report['items']))

    def test_installed_doctor_detects_path_shadowing_and_drift(self):
        with IsolatedHome() as h:
            self.assertEqual(h.install('--port', '7890', '--timezone', 'Asia/Jakarta').returncode, 0)
            # Introduce drift in claude.env
            env_file = h.root / 'claude.env'
            env_file.write_text(env_file.read_text() + '# drift\n')

            with mock.patch('claude_envlock.doctor.gate', side_effect=RuntimeError('connection refused')):
                report = doctor.run_diagnostics(
                    h.root, home=h.home, env={'PATH': str(h.claude.parent), 'ALL_PROXY': 'socks5://127.0.0.1:7891'},
                )
            self.assertTrue(report['installed'])
            self.assertGreaterEqual(report['counts']['FAIL'], 2)
            sections = {(i['level'], i['section']) for i in report['items']}
            self.assertIn(('FAIL', 'proxy'), sections)
            self.assertIn(('FAIL', 'integrity'), sections)
            self.assertIn(('WARN', 'shell'), sections)
            for item in report['items']:
                if item['level'] == 'FAIL':
                    self.assertTrue(item.get('fix'))


class WizardTests(unittest.TestCase):
    def _make_io(self, lines):
        out = io.StringIO()
        return wizard.PromptIO(io.StringIO('\n'.join(lines) + '\n'), out), out

    def test_discover_active_ports_filters_open_ports_and_prioritizes_system_proxy(self):
        alive = wizard.discover_active_ports(
            extra_ports=(7890,),
            system_port=6152,
            check_port_fn=lambda p: p in (6152, 7897),
        )
        self.assertEqual([p for p, _ in alive], [6152, 7897])
        self.assertIn('system proxy', alive[0][1])

    def test_fresh_interactive_install_can_select_discovered_port_by_index(self):
        with IsolatedHome() as h:
            # Select [2] from discovered ports, accept tz/ips/policy/takeover defaults, confirm 'y'
            prompt_io, out = self._make_io(['2', '', '', '', '', 'y'])
            fake_discover = lambda **_kw: [(6152, 'Surge'), (7897, 'Clash Verge')]
            fake_probe = lambda _r, p: (True, {'ip': '203.0.113.5', 'loc': 'JP'}, None)

            args = installer.parse_args(['--app-dir', str(h.app), '--claude', str(h.claude)])
            with mock.patch('claude_envlock.installer.timezone_mismatch', return_value=None):
                code = wizard.run_setup(args, home=h.home, root=h.root, io=prompt_io,
                                        probe_fn=fake_probe, system_port=None,
                                        discover_ports_fn=fake_discover)
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn('[1] 6152 (Surge)', out.getvalue())
            self.assertIn('[2] 7897 (Clash Verge)', out.getvalue())
            cfg = installer.load_previous_config(h.root)
            self.assertEqual(cfg.port, 7897)

    def test_fresh_interactive_install_succeeds_with_retry_and_confirmation(self):
        with IsolatedHome() as h:
            # 1) bad port 9999 -> fails -> retry 'y' -> good port 6152
            # 2) timezone accept suggested Asia/Tokyo ('')
            # 3) exit ips ('off')
            # 4) on_mismatch ('prompt')
            # 5) takeover ('n')
            # 6) confirm apply ('y')
            prompt_io, out = self._make_io(['9999', 'y', '6152', '', '', '', 'n', 'y'])

            def fake_probe(_root, port):
                if port == 9999:
                    return False, None, 'refused'
                return True, {'ip': '203.0.113.5', 'loc': 'JP'}, None

            args = installer.parse_args(['--app-dir', str(h.app), '--claude', str(h.claude)])
            with mock.patch('claude_envlock.installer.timezone_mismatch', return_value=None):
                code = wizard.run_setup(args, home=h.home, root=h.root, io=prompt_io,
                                        probe_fn=fake_probe, system_port=None,
                                        discover_ports_fn=lambda **_kw: [])
            self.assertEqual(code, 0, out.getvalue())
            self.assertTrue((h.root / 'config.json').exists())
            cfg = installer.load_previous_config(h.root)
            self.assertEqual(cfg.port, 6152)
            self.assertEqual(cfg.cli_timezone, 'Asia/Tokyo')
            self.assertIn('Equivalent non-interactive command:', out.getvalue())

    def test_fresh_interactive_cancel_writes_nothing(self):
        with IsolatedHome() as h:
            prompt_io, out = self._make_io(['7890', '', '', '', '', 'n'])
            fake_probe = lambda _r, _p: (True, {'ip': '203.0.113.5', 'loc': 'JP'}, None)
            args = installer.parse_args(['--app-dir', str(h.app), '--claude', str(h.claude)])
            with mock.patch('claude_envlock.installer.timezone_mismatch', return_value=None):
                code = wizard.run_setup(args, home=h.home, root=h.root, io=prompt_io,
                                        probe_fn=fake_probe, system_port=None,
                                        discover_ports_fn=lambda **_kw: [])
            self.assertEqual(code, 0)
            self.assertIn('Cancelled', out.getvalue())
            self.assertFalse((h.root / 'config.json').exists())

    def test_existing_install_uses_numbered_single_field_edit_menu(self):
        with IsolatedHome() as h:
            self.assertEqual(h.install('--port', '7890', '--timezone', 'Asia/Jakarta').returncode, 0)
            # Edit [1] port -> 6152, edit [3] allowlist -> 198.51.100.0/24, choose [6] apply, confirm 'y'
            prompt_io, out = self._make_io(['1', '6152', '3', '198.51.100.0/24', '6', 'y'])
            fake_probe = lambda _r, _p: (True, {'ip': '198.51.100.9', 'loc': 'ID'}, None)
            args = installer.parse_args(['--app-dir', str(h.app), '--claude', str(h.claude)])
            with mock.patch('claude_envlock.installer.timezone_mismatch', return_value=None):
                code = wizard.run_setup(args, home=h.home, root=h.root, io=prompt_io,
                                        probe_fn=fake_probe, system_port=None,
                                        discover_ports_fn=lambda **_kw: [])
            self.assertEqual(code, 0, out.getvalue())
            cfg = installer.load_previous_config(h.root)
            self.assertEqual(cfg.port, 6152)
            self.assertEqual(cfg.allowed_exit_ips, ('198.51.100.0/24',))
            entries = history.load_entries(h.root, kind='changes', limit=5)
            self.assertEqual(entries[0]['action'], 'apply')
            self.assertEqual(entries[0]['changes']['port'], {'from': 7890, 'to': 6152})


class TakeoverTests(unittest.TestCase):
    def test_symlink_takeover_and_lossless_rollback(self):
        with IsolatedHome() as h:
            real_v1 = write_executable(h.home / '.local' / 'share' / 'claude' / 'versions' / '2.0.0', '#!/bin/sh\nexit 0\n')
            native_link = h.home / '.local' / 'bin' / 'claude'
            native_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(real_v1), str(native_link))

            res = h.install('--takeover', '--claude', str(native_link), claude=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(takeover.is_our_shim_link(native_link, h.root))
            cfg = installer.load_previous_config(h.root)
            self.assertTrue(cfg.takeover)
            self.assertEqual(cfg.cli_candidates, (str(real_v1.resolve()),))
            self.assertEqual(integrity.verify(cfg, home=h.home), [])

            # Re-install is idempotent
            res2 = h.install('--claude', str(native_link), claude=False)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn('Already up to date', res2.stdout)

            # Rollback restores original symlink exactly
            rb = h.rollback()
            self.assertEqual(rb.returncode, 0, rb.stderr)
            self.assertTrue(native_link.is_symlink())
            self.assertEqual(os.readlink(str(native_link)), str(real_v1))

    def test_regular_binary_takeover_and_disable(self):
        with IsolatedHome() as h:
            res = h.install('--takeover')
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(takeover.is_our_shim_link(h.claude, h.root))
            hidden = h.claude.with_name(h.claude.name + takeover.HIDDEN_SUFFIX)
            self.assertTrue(hidden.is_file())

            # Disabling takeover restores the original file
            res2 = h.install('--no-takeover')
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertFalse(h.claude.is_symlink())
            self.assertTrue(h.claude.is_file())
            self.assertFalse(hidden.exists())

    def test_claude_update_is_intercepted_and_rewraps_new_version(self):
        with IsolatedHome() as h:
            versions = h.home / '.local' / 'share' / 'claude' / 'versions'
            v2 = write_executable(versions / '2.1.0', '#!/bin/sh\necho v2.1.0\n')
            native_link = h.home / '.local' / 'bin' / 'claude'
            native_link.parent.mkdir(parents=True, exist_ok=True)
            # Fake v1 binary: when invoked with `update`, it overwrites ~/.local/bin/claude -> v2
            v1_script = '#!/bin/sh\nif [ "$1" = "update" ]; then ln -sf "{}" "{}"; fi\nexit 0\n'.format(v2, native_link)
            v1 = write_executable(versions / '2.0.0', v1_script)
            os.symlink(str(v1), str(native_link))

            res = h.install('--takeover', '--claude', str(native_link), claude=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            cfg = installer.load_previous_config(h.root)

            with mock.patch('claude_envlock.launchers.preflight', return_value=None):
                with self.assertRaises(SystemExit) as ctx:
                    launchers.run_cli(cfg, ['update'])
            self.assertEqual(ctx.exception.code, 0)

            # Native link was automatically re-wrapped, config updated to v2, and integrity stays clean
            self.assertTrue(takeover.is_our_shim_link(native_link, h.root))
            new_cfg = installer.load_previous_config(h.root)
            self.assertEqual(new_cfg.cli_candidates, (str(v2.resolve()),))
            self.assertEqual(integrity.verify(new_cfg, home=h.home), [])
            entries = history.load_entries(h.root, kind='changes', limit=5)
            self.assertEqual(entries[0]['action'], 're-takeover')

    def test_overwritten_takeover_link_is_flagged_by_integrity(self):
        with IsolatedHome() as h:
            real_v1 = write_executable(h.home / '.local' / 'share' / 'claude' / 'versions' / '2.0.0', '#!/bin/sh\nexit 0\n')
            native_link = h.home / '.local' / 'bin' / 'claude'
            native_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(real_v1), str(native_link))

            self.assertEqual(h.install('--takeover', '--claude', str(native_link), claude=False).returncode, 0)
            # Simulate external brew upgrade overwriting the link
            native_link.unlink()
            os.symlink(str(real_v1), str(native_link))

            cfg = installer.load_previous_config(h.root)
            problems = integrity.verify(cfg, home=h.home)
            self.assertTrue(any('Takeover link overwritten' in p for p in problems), problems)


class UnifiedCliTests(unittest.TestCase):
    def test_claude_envlock_shim_subcommands(self):
        with IsolatedHome() as h:
            self.assertEqual(h.install('--port', '7890', '--timezone', 'Asia/Jakarta').returncode, 0)
            shim = h.root / 'bin' / 'claude-envlock'
            self.assertTrue(shim.exists())

            help_res = subprocess.run([str(shim), '--help'], env=h.env, text=True, capture_output=True)
            self.assertEqual(help_res.returncode, 0)
            self.assertIn('doctor', help_res.stdout)
            self.assertIn('history', help_res.stdout)

            hist_res = subprocess.run([str(shim), 'history', '--json'], env=h.env, text=True, capture_output=True)
            self.assertEqual(hist_res.returncode, 0, hist_res.stderr)
            items = json.loads(hist_res.stdout)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]['action'], 'install')

            rb_res = subprocess.run([str(shim), 'rollback', '--check'], env=h.env, text=True, capture_output=True)
            self.assertEqual(rb_res.returncode, 0, rb_res.stderr)

    def test_check_supports_json_output(self):
        cfg = make_config(allowed_exit_ips=('203.0.113.0/24',))
        buf = io.StringIO()
        with mock.patch('claude_envlock.cli.gate', return_value=None), \
             mock.patch('claude_envlock.cli.exit_trace', return_value={'ip': '203.0.113.10', 'loc': 'ID'}), \
             mock.patch('claude_envlock.cli.timezone_mismatch', return_value=None), \
             mock.patch('claude_envlock.cli.integrity.verify', return_value=[]), \
             mock.patch('sys.stdout', buf):
            cli.check(cfg, ['--json'])
        data = json.loads(buf.getvalue())
        self.assertTrue(data['ok'])
        self.assertEqual(data['exit_country'], 'ID')

    def test_install_py_forwards_history_subcommand(self):
        with IsolatedHome() as h:
            self.assertEqual(h.install().returncode, 0)
            res = subprocess.run([sys.executable, '-I', str(REPO / 'install.py'), 'history', '--json'],
                                 env=h.env, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)[0]['action'], 'install')


if __name__ == '__main__':
    unittest.main()
