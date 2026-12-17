import tempfile
from pathlib import Path

from agent_pipeline.config import CONFIG_NAME, load_config
from agent_pipeline.init import run, write_agents, AGENTS_BEGIN, AGENTS_END
from tests.helpers import HermeticTestCase


CONFIG = '''# Keep this comment
[accounts]
enabled = ["claude", "qwen"]
[models]
allow_metered = ["opus"]
disabled = ["haiku"]
[limits]
max_parallel = 5
[project]
trunk = "main" # branch
gate = "make test" # gate
 gate_written = ["Cargo.lock"]
never_send = [".env"]
worktree_setup = "echo setup"
[quota.claude]
windows = ["5h"]
[profiles.kimi]
base_url = "https://example.test"
key_env = "KIMI_API_KEY"
key_as = "ANTHROPIC_AUTH_TOKEN"
model = "kimi"
'''


class InitForceTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        (self.repo / '.git').mkdir()
        self.path = self.repo / CONFIG_NAME

    def test_legacy_agents_block_upgrades_and_preserves_crlf_surroundings(self):
        path = self.repo / 'AGENTS.md'
        prefix, suffix = b'prefix\r\n', b'\r\nsuffix\r\n'
        path.write_bytes(prefix + AGENTS_BEGIN + b'\r\n/old/machine/SKILL.md\r\n' + AGENTS_END + suffix)
        self.assertEqual(write_agents(self.repo)[1], 'updated')
        updated = path.read_bytes()
        self.assertTrue(updated.startswith(prefix + AGENTS_BEGIN))
        self.assertTrue(updated.endswith(AGENTS_END + suffix))
        self.assertNotIn(b'/old/machine/SKILL.md', updated)
        self.assertNotIn(b'\n', updated.replace(b'\r\n', b''))
        self.assertEqual(write_agents(self.repo)[1], 'unchanged')
        self.assertEqual(path.read_bytes(), updated)

    def test_force_preserves_loaded_config_and_bytes(self):
        self.path.write_text(CONFIG)
        before = load_config(self.repo)
        run(self.repo, force=True)
        self.assertEqual(load_config(self.repo), before)
        self.assertEqual(self.path.read_text(), CONFIG)
        self.assertEqual((self.repo / (CONFIG_NAME + '.bak')).read_text(), CONFIG)

    def test_explicit_overrides_change_only_requested_value(self):
        for kwargs, old, new in [({'gate': 'python -m test'}, 'gate = "make test" # gate', 'gate = "python -m test"'),
                                 ({'trunk': 'release'}, 'trunk = "main" # branch', 'trunk = "release"')]:
            with self.subTest(kwargs=kwargs):
                self.path.write_text(CONFIG)
                run(self.repo, force=True, **kwargs)
                self.assertEqual(self.path.read_text(), CONFIG.replace(old, new, 1))
                load_config(self.repo)

    def test_unsafe_toml_forms_fall_back_to_fresh_config(self):
        for original in (
            'project = { trunk = "main", gate = "old" }\n',
            'project.trunk = "main"\nproject.gate = "old"\n',
            'project = { trunk = "main" }\n',
            '[project]\ntrunk = "main"\ngate = """old\ncommand"""\n',
        ):
            with self.subTest(original=original):
                self.path.write_text(original)
                result = run(self.repo, force=True, gate='new')
                self.assertEqual((self.repo / (CONFIG_NAME + '.bak')).read_text(), original)
                self.assertIn('not carried over', '\n'.join(result.lines))
                self.assertEqual(load_config(self.repo).project.gate, 'new')

    def test_overrides_preserve_newlines_and_add_project_table(self):
        for original, expected in (
            ('[project]\r\ntrunk = "main"\r\ngate = "old"\r\n', '[project]\r\ntrunk = "main"\r\ngate = "new"\r\n'),
            ('[models]\ndisabled = []\n', '[models]\ndisabled = []\n[project]\ngate = "new"\n'),
        ):
            with self.subTest(original=original):
                self.path.write_bytes(original.encode())
                run(self.repo, force=True, gate='new')
                self.assertEqual(self.path.read_bytes(), expected.encode())
                self.assertEqual(load_config(self.repo).project.gate, 'new')

    def test_detected_gate_is_added_without_changing_other_settings(self):
        original = '[project]\ntrunk = "main"\n# keep\n'
        self.path.write_text(original)
        (self.repo / 'go.mod').write_text('module example\n')
        run(self.repo, force=True)
        self.assertEqual(self.path.read_text(), '[project]\ngate = "go test ./..."\ntrunk = "main"\n# keep\n')
        self.assertEqual(load_config(self.repo).project.gate, 'go test ./...')

    def test_fresh_config_loads_and_uses_canonical_keys(self):
        result = run(self.repo, trunk='main')
        self.assertIn('aa doctor --json', '\n'.join(result.lines))
        self.assertEqual(result.data['next'], 'aa doctor --json')
        load_config(self.repo)
        text = self.path.read_text()
        self.assertIn('max_parallel = ', text)
        self.assertIn('gate_written = ', text)
        self.assertNotIn('enabled = true }', text)
        self.assertIn('enabled = ', text)

    def test_repeat_init_recommends_current_doctor_command(self):
        run(self.repo, trunk='main')
        result = run(self.repo)
        self.assertIn('aa doctor --json', '\n'.join(result.lines))
        self.assertEqual(result.data['next'], 'aa doctor --json')
        self.assertNotIn('ap doctor', '\n'.join(result.lines))

    def test_invalid_previous_config_reports_fallback_and_backup(self):
        old = '[git]\ntrunk = "old"\n'
        self.path.write_text(old)
        result = run(self.repo, force=True, trunk='main')
        load_config(self.repo)
        self.assertEqual((self.repo / (CONFIG_NAME + '.bak')).read_text(), old)
        self.assertIn('not carried over', '\n'.join(result.lines))
