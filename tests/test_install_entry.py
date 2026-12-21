import contextlib
import fnmatch
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import agent_pipeline
from agent_pipeline import cli, init
from tests.helpers import HermeticTestCase

ROOT = Path(__file__).resolve().parents[1]
BEGIN = '<!-- BEGIN agent-pipeline -->'
END = '<!-- END agent-pipeline -->'


class InstallEntryTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.repo = Path(td.name)
        (self.repo / '.git').mkdir()

    def run_init(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(['--repo', str(self.repo), 'init', '--trunk', 'main', *args])
        return code, out.getvalue(), err.getvalue()

    def test_cli_prog_and_launcher_rename(self):
        self.assertEqual(cli.build_parser().prog, 'aa')
        self.assertIn('usage: aa', cli.build_parser().format_help())
        self.assertTrue((ROOT / 'bin/aa').is_file())
        self.assertFalse((ROOT / 'bin/ap').exists())

    def test_agents_create_and_idempotence(self):
        code, out, err = self.run_init('--agents', '--json')
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        path = self.repo / 'AGENTS.md'
        self.assertEqual((data['agents_path'], data['agents_action']), (str(path), 'created'))
        original = path.read_bytes()
        self.assertIn(BEGIN.encode(), original)
        self.assertIn(END.encode(), original)
        text = original.decode()
        self.assertNotIn(str(ROOT), text)
        self.assertNotIn(str(self.repo), text)
        self.assertNotIn(str(Path.home()), text)
        # Any absolute POSIX path (a slash after start/whitespace/quote/backtick/paren, then a name and another segment).
        self.assertIsNone(re.search(r'(?:^|[\s`"\'(])/[\w.-]+/[\w.-]', text), text)
        self.assertIsNone(re.search(r'\b[A-Za-z]:\\', text), text)
        for phrase in ('AP_RUN_ID', 'isolated `aa` worker', 'assigned prompt', 'declared files',
                       'verification command', 'STATUS:', 'never invoke `aa`', 'run the `orchestrate` loop',
                       'edit the backlog', 'commit, merge, or push to trunk', 'unset',
                       'agents-agent:orchestrate', 'Delivery Profile', '[project] profile',
                       'docs/aa-profile.md', 'docs/ap-profile.md', 'CLAUDE.md'):
            self.assertIn(phrase, text)
        code, out, err = self.run_init('--agents', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['agents_action'], 'unchanged')
        self.assertEqual(path.read_bytes(), original)

    def test_append_and_update_preserve_other_bytes(self):
        path = self.repo / 'AGENTS.md'
        prefix = b'Existing text\r\nwithout final newline'
        path.write_bytes(prefix)
        code, out, err = self.run_init('--agents', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['agents_action'], 'appended')
        self.assertTrue(path.read_bytes().startswith(prefix))
        old = b'prefix\r\n' + BEGIN.encode() + b'\nold\n' + END.encode() + b'\nsuffix\r\n'
        path.write_bytes(old)
        code, out, err = self.run_init('--agents', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['agents_action'], 'updated')
        self.assertTrue(path.read_bytes().startswith(b'prefix\r\n'))
        self.assertTrue(path.read_bytes().endswith(b'\nsuffix\r\n'))

    def test_symlink_outside_refused_and_no_flag_untouched(self):
        outside = self.repo.parent / (self.repo.name + '-outside')
        self.addCleanup(outside.unlink, missing_ok=True)
        outside.write_text('untouched')
        (self.repo / 'AGENTS.md').symlink_to(outside)
        code, _, err = self.run_init('--json')
        self.assertEqual(code, 0, err)
        code, _, err = self.run_init('--agents', '--json')
        self.assertNotEqual(code, 0)
        self.assertIn('resolves outside', err)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_missing_skill_falls_back(self):
        with mock.patch.object(init, 'ORCHESTRATE_SKILL', self.repo / 'missing'):
            code, out, err = self.run_init('--agents')
        self.assertEqual(code, 0, err)
        self.assertIn('orchestrate', out.lower())
        self.assertFalse((self.repo / 'AGENTS.md').exists())

    def test_metadata_and_version(self):
        plugin = json.loads((ROOT / '.claude-plugin/plugin.json').read_text())
        self.assertEqual(agent_pipeline.__version__, plugin['version'])
        proc = subprocess.run([str(ROOT / 'bin/aa'), '--version'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), agent_pipeline.__version__)
        metadata = tomllib.loads((ROOT / 'pyproject.toml').read_text())
        project = metadata['project']
        self.assertEqual(project['name'], 'agents-agent')
        self.assertEqual(project.get('dependencies', []), [])
        scripts = project['scripts']
        self.assertEqual(set(scripts), {'aa'})
        module, name = scripts['aa'].split(':')
        self.assertTrue(callable(getattr(importlib.import_module(module), name)))

        setuptools = metadata['tool']['setuptools']
        packages = setuptools['packages']
        package_data = setuptools['package-data']
        skills = sorted((ROOT / 'skills').glob('*/SKILL.md'))
        self.assertEqual(len(skills), 4)
        paths = [ROOT / 'templates/pipeline.toml']
        for skill in skills:
            paths.extend((skill.parent / link).resolve() for link in
                         re.findall(r'`(\.\./[^`]+)`', skill.read_text()))
        listed = {d.parent.relative_to(ROOT).as_posix().replace('/', '.') for d in (ROOT / 'agent_pipeline').rglob('__init__.py')}
        self.assertEqual(listed - set(packages), set(), 'a code package is missing from pyproject packages')
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(path.is_file())
                package = 'agent_pipeline.' + '.'.join(path.parent.relative_to(ROOT).parts)
                self.assertIn(package, packages)
                self.assertTrue(any(fnmatch.fnmatchcase(path.name, pattern)
                                    for pattern in package_data.get(package, [])))


class DevcontainerTemplateTests(HermeticTestCase):
    def load(self, rel):
        return json.loads((ROOT / rel).read_text())

    def test_template_contents(self):
        text = (ROOT / 'templates/devcontainer.json').read_text()
        data = json.loads(text)
        self.assertIn('pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.2', data['postCreateCommand'])
        self.assertIn('echo danger-full-access | sudo tee /etc/agents-agent/codex-sandbox',
                      data['postCreateCommand'])
        self.assertNotIn('/opt/agent-pipeline', text)
        self.assertNotIn('jkeaney/agent-pipeline', text)
        for volume in ('claude-config', 'codex-config', 'qwen-config', 'gemini-config', 'ap-state', 'ap-config'):
            self.assertTrue(any(m.startswith(f'source={volume},') for m in data['mounts']), volume)
        for name in ('AP_STATE_HOME', 'AP_CONFIG_HOME', 'AP_WORKTREE_ROOT'):
            self.assertIn(name, data['containerEnv'])
        self.assertNotRegex(text, r'(\$\{localEnv:HOME\}|~)/dev/|dev/(tools|agent-pipeline)')
        self.assertFalse([m for m in data['mounts'] if 'type=bind' in m])
        self.assertEqual(data['features']['ghcr.io/devcontainers/features/python:1'], {'version': '3.12'})
        for name in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'AP_STATE_HOME', 'AP_CONFIG_HOME', 'AP_WORKTREE_ROOT'):
            self.assertIn(name, data['containerEnv'])
        self.assertNotIn('remoteEnv', data)
        self.assertEqual(data['runArgs'], ['--cpus=3', '--name=PROJECT', '--memory=3g', '--hostname=PROJECT-dev'])
        self.assertIs(data['init'], True)
        package_data = tomllib.loads((ROOT / 'pyproject.toml').read_text())['tool']['setuptools']['package-data']
        self.assertTrue(any(fnmatch.fnmatchcase('devcontainer.json', p) for p in package_data['agent_pipeline.templates']))

    def swapped_template(self):
        return json.loads((ROOT / 'templates/devcontainer.json').read_text().replace('PROJECT', 'agent-pipeline'))

    def test_devcontainer_guide_uses_pinned_agents_agent_install(self):
        guide = (ROOT / 'references/devcontainer.md').read_text()
        self.assertIn('git+https://github.com/jkeaney/agents-agent.git@v2.2.2', guide)
        self.assertNotIn('git+https://github.com/jkeaney/agent-pipeline', guide)
        self.assertIn('claude plugin marketplace add jkeaney/agents-agent', guide)
        self.assertNotIn('marketplace add jkeaney/agent-pipeline', guide)
        self.assertIn('claude plugin install agents-agent@agents-agent\n', guide)
        self.assertNotIn('claude plugin install agent-pipeline@agent-pipeline', guide)
        self.assertNotRegex(guide, r'`ap (--version|doctor)')
        self.assertIn('`aa --version`', guide)
        self.assertIn('aa doctor --json', guide)

    def test_own_container_matches_template(self):
        tpl = self.load('templates/devcontainer.json')
        own = self.load('.devcontainer/devcontainer.json')
        swapped = self.swapped_template()
        for key in ('containerEnv', 'runArgs', 'workspaceMount'):
            self.assertEqual(swapped[key], own[key], key)
        # AA's own checkout lives in clean-root, not the template's <project>/main.
        self.assertEqual(own['workspaceFolder'], '/workspaces/agent-pipeline/clean-root')
        self.assertEqual(own['runArgs'], ['--cpus=3', '--name=agent-pipeline', '--memory=3g', '--hostname=agent-pipeline-dev'])
        self.assertIs(own['init'], True)
        self.assertIs(tpl['init'], True)
        self.assertEqual(self.mount_differences(swapped, own), [])
        self.assertEqual(own['mounts'], [self.OWN_SOURCE, *swapped['mounts']])
        self.assertIn('pip install -e .', own['postCreateCommand'])

    OWN_SOURCE = 'source=${localWorkspaceFolder},target=/opt/agent-pipeline,type=bind,readonly'

    def mount_differences(self, swapped, own):
        """Mounts that differ, allowing only OWN_SOURCE as the single extra mount in ap's own container."""
        expected = [self.OWN_SOURCE, *swapped['mounts']]
        return [(a, b) for a, b in zip(expected, own['mounts']) if a != b] + (
            [] if len(expected) == len(own['mounts']) else ['length'])

    def test_own_container_mount_differences_are_limited(self):
        swapped = self.swapped_template()
        own = self.load('.devcontainer/devcontainer.json')
        self.assertIn(self.OWN_SOURCE, own['mounts'])
        patched = json.loads(json.dumps(own))
        patched['mounts'] = [m.replace('source=claude-config', 'source=other') for m in patched['mounts']]
        self.assertEqual(len(self.mount_differences(swapped, patched)), 1)
        patched = json.loads(json.dumps(own))
        patched['mounts'] = [self.OWN_SOURCE.replace(',readonly', '') if m == self.OWN_SOURCE else m
                             for m in patched['mounts']]
        self.assertEqual(len(self.mount_differences(swapped, patched)), 1)
        patched = json.loads(json.dumps(own))
        patched['mounts'].append('source=${localEnv:HOME}/extra,target=/opt/extra,type=bind')
        self.assertEqual(self.mount_differences(swapped, patched), ['length'])

    def test_launcher_version_through_outside_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            link = Path(td).resolve() / 'aa'
            link.symlink_to(ROOT / 'bin/aa')
            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
            proc = subprocess.run([str(link), '--version'], cwd=td, capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), agent_pipeline.__version__)


class IsolatedInstallTests(HermeticTestCase):
    """Build the package from a copy of the source into a throwaway target and exercise it.

    Environment: `pip install --no-deps --no-index --no-build-isolation --no-cache-dir --target`,
    with `HOME` and every `AP_*` home pointed at temporary directories. The source checkout, the
    user's pip cache and real installations are never written to."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        td = tempfile.TemporaryDirectory(prefix="ap-install-")
        cls.addClassCleanup(td.cleanup)
        cls.tmp = Path(td.name)
        src = cls.tmp / "src"
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(
            '.git', '__pycache__', 'build', '*.egg-info', 'backlog', 'docs', 'tests'))
        cls.target = cls.tmp / "site"
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        cls.build_home = cls.tmp / "build-home"
        cls.build_home.mkdir()
        proc = cls.pip_install(src, cls.target, cls.build_home, cls.tmp, **cls.build_env())
        if proc.returncode != 0:
            raise unittest.SkipTest(f'cannot build an isolated install here: {proc.stderr[-400:]}')

    @classmethod
    def build_env(cls):
        return {}

    @staticmethod
    def pip_install(src, target, build_home, cwd, **extra_env):
        """Run the pip build with its own HOME so build-time probes (rustc proxies) never touch the runtime HOME."""
        env = {**os.environ, 'HOME': str(build_home), 'PIP_CONFIG_FILE': os.devnull, **extra_env}
        return subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '--no-deps', '--no-index', '--no-build-isolation',
             '--no-cache-dir', '--disable-pip-version-check', '--target', str(target), str(src)],
            capture_output=True, text=True, env=env, cwd=cwd)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
        return {**env, 'HOME': str(self.home), 'PYTHONPATH': str(self.target), **extra}

    def test_installed_entry_point_and_modules_come_from_the_install(self):
        script = self.target / 'bin' / 'aa'
        proc = subprocess.run([sys.executable, str(script), '--version'], capture_output=True, text=True,
                              env=self.env(), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), agent_pipeline.__version__)
        proc = subprocess.run([sys.executable, '-c', 'import agent_pipeline as a; print(a.__file__)'],
                              capture_output=True, text=True, env=self.env(), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(Path(proc.stdout.strip()).resolve().is_relative_to(self.target.resolve()), proc.stdout)

    def test_release_install_prints_1_8_0_and_lists_the_four_skills_in_isolation(self):
        """AP-959: the installed `ap --version` is the release; no AP_* variable or real home leaks in."""
        state, config = self.tmp / 'iso-state', self.tmp / 'iso-config'
        env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH' and not k.startswith('AP_')}
        env.update(HOME=str(self.home), AP_STATE_HOME=str(state), AP_CONFIG_HOME=str(config),
                   PYTHONPATH=str(self.target))
        before = sorted(p.name for p in self.home.iterdir())
        proc = subprocess.run([sys.executable, str(self.target / 'bin' / 'aa'), '--version'],
                              capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), agent_pipeline.__version__)
        installed = json.loads((ROOT / '.claude-plugin/plugin.json').read_text())['version']
        self.assertEqual(installed, agent_pipeline.__version__)
        pkg = self.target / 'agent_pipeline'
        self.assertEqual(sorted(p.name for p in (pkg / 'skills').iterdir() if p.is_dir()),
                         ['onboard', 'orchestrate', 'review', 'triage'])
        for rel in ('references/providers.md', 'skills/orchestrate/SKILL.md', 'templates/pipeline.toml', 'templates/devcontainer.json'):
            self.assertTrue((pkg / rel).is_file(), rel)
        # no generic top-level folders next to the package: they could clash with other packages
        for name in ('skills', 'references', 'templates'):
            self.assertFalse((self.target / name).exists(), name)
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), before)
        self.assertFalse(state.exists() and any(state.iterdir()))
        self.assertFalse(config.exists() and any(config.iterdir()))

    def test_packaged_skills_references_and_templates_are_present(self):
        for skill in sorted((ROOT / 'skills').glob('*/SKILL.md')):
            installed = self.target / 'agent_pipeline' / 'skills' / skill.parent.name / 'SKILL.md'
            with self.subTest(skill=skill.parent.name):
                self.assertEqual(installed.read_bytes(), skill.read_bytes())
                for link in re.findall(r'`(\.\./[^`]+)`', skill.read_text()):
                    self.assertTrue((installed.parent / link).resolve().is_file(), link)
        for rel in ('agent_pipeline/templates/pipeline.toml', 'agent_pipeline/templates/devcontainer.json', 'agent_pipeline/models.toml'):
            self.assertTrue((self.target / rel).is_file(), rel)
        self.assertEqual(tomllib.loads((self.target / 'agent_pipeline/templates/pipeline.toml').read_text()).get('schema'), None)
        data = json.loads((self.target / 'agent_pipeline/templates/devcontainer.json').read_text())
        self.assertEqual(data, json.loads((ROOT / 'templates/devcontainer.json').read_text()))
        self.assertIn('containerEnv', data)

    def test_installed_quick_doctor_in_clean_non_python_project(self):
        project = self.tmp / 'web'
        project.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(project)], check=True, env=self.env())
        (project / 'package.json').write_text(json.dumps({'scripts': {'test': 'node --test'}}))
        proc = subprocess.run(
            [sys.executable, str(self.target / 'bin' / 'aa'), '--repo', str(project), 'doctor', '--quick', '--json'],
            capture_output=True, text=True, cwd=self.tmp,
            env=self.env(AP_STATE_HOME=str(self.tmp / 'state'), AP_CONFIG_HOME=str(self.tmp / 'config'),
                         AP_WORKTREE_ROOT=str(self.tmp / 'worktrees')))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual((payload['has_config'], payload['detected_gate']), (False, 'npm test'))
        self.assertEqual(Path(payload['providers_ref']).resolve(), (self.target / 'agent_pipeline/references/providers.md').resolve())
        self.assertTrue(Path(payload['providers_ref']).is_file())
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [])


class RustcProxyBuildTests(unittest.TestCase):
    """AP-1010: run the real IsolatedInstallTests.setUpClass with a rustc proxy that creates $HOME/.rustup."""

    def test_pip_build_side_effects_stay_out_of_the_runtime_home(self):
        with tempfile.TemporaryDirectory(prefix="ap-rustc-") as td:
            root = Path(td)
            bin_dir, hook = root / 'bin', root / 'hook'
            bin_dir.mkdir()
            hook.mkdir()
            rustc = bin_dir / 'rustc'
            rustc.write_text('#!/bin/sh\nmkdir -p "$HOME/.rustup"\necho "rustc 0.0.0"\n')
            rustc.chmod(0o755)
            # pip's interpreter probes rustc at startup, as a real build backend would
            (hook / 'sitecustomize.py').write_text(
                'import subprocess\nsubprocess.run(["rustc", "--version"], capture_output=True)\n')
            extra = {'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', 'PYTHONPATH': str(hook)}

            class Proxied(IsolatedInstallTests):
                @classmethod
                def build_env(cls):
                    return extra

            Proxied.__test__ = False
            try:
                Proxied.setUpClass()
            except unittest.SkipTest as exc:
                self.skipTest(str(exc))
            try:
                self.assertTrue((Proxied.build_home / '.rustup').is_dir(),
                                'proxy never ran: the simulation is not exercising pip')
                self.assertEqual(sorted(p.name for p in Proxied.home.iterdir()), [])
            finally:
                Proxied.doClassCleanups()


class PublicMetadataTests(HermeticTestCase):
    """Open-source essentials: LICENSE, SECURITY.md, complete [project] metadata, and a real wheel."""

    def project(self):
        return tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']

    def test_license_and_security_files_exist(self):
        license_text = (ROOT / 'LICENSE').read_text(encoding='utf-8')
        self.assertIn('MIT License', license_text)
        self.assertIn('Copyright (c) 2026 jkeaney', license_text)
        security = (ROOT / 'SECURITY.md').read_text(encoding='utf-8')
        self.assertIn('https://github.com/jkeaney/agents-agent/security/advisories/new', security)

    def test_pyproject_project_metadata(self):
        project = self.project()
        self.assertEqual(project['name'], 'agents-agent')
        self.assertEqual(project['dynamic'], ['version'])
        self.assertEqual(project['dependencies'], [])
        self.assertTrue(project['description'].strip())
        self.assertEqual(project['readme'], 'README.md')
        self.assertEqual(project['license'], {'text': 'MIT'})
        self.assertEqual(project['authors'], [{'name': 'jkeaney'}])
        for classifier in ('Programming Language :: Python :: 3 :: Only', 'Programming Language :: Python :: 3.11',
                           'Programming Language :: Python :: 3.12', 'Programming Language :: Python :: 3.13',
                           'License :: OSI Approved :: MIT License', 'Operating System :: POSIX',
                           'Operating System :: MacOS', 'Operating System :: POSIX :: Linux',
                           'Environment :: Console', 'Topic :: Software Development :: Build Tools'):
            self.assertIn(classifier, project['classifiers'])
        slug = 'https://github.com/jkeaney/agents-agent'
        self.assertEqual(project['urls'], {
            'Homepage': slug, 'Repository': slug + '.git', 'Issues': slug + '/issues',
            'Changelog': slug + '/blob/main/CHANGELOG.md'})

    def test_public_files_have_no_private_emails_or_paths(self):
        for name in ('LICENSE', 'SECURITY.md', 'pyproject.toml'):
            text = (ROOT / name).read_text(encoding='utf-8')
            self.assertNotRegex(text, r'@gmail\.com', name)
            self.assertNotIn('/home/', text, name)
            self.assertNotIn('/workspaces/', text, name)

    def test_wheel_metadata_carries_summary_and_license(self):
        import zipfile
        with tempfile.TemporaryDirectory(prefix='ap-wheel-') as td:
            tmp = Path(td)
            src = tmp / 'src'
            shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(
                '.git', '__pycache__', 'build', '*.egg-info', 'backlog', 'docs', 'tests'))
            out = tmp / 'out'
            out.mkdir()
            env = {**os.environ, 'HOME': str(tmp), 'PIP_CONFIG_FILE': os.devnull}
            proc = subprocess.run(
                [sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--no-build-isolation', '--no-cache-dir',
                 '--disable-pip-version-check', '-w', str(out), str(src)],
                capture_output=True, text=True, env=env, cwd=tmp)
            if proc.returncode != 0:
                self.skipTest(f'cannot build a wheel here: {proc.stderr[-400:]}')
            wheels = list(out.glob('*.whl'))
            self.assertEqual(len(wheels), 1)
            with zipfile.ZipFile(wheels[0]) as zf:
                names = zf.namelist()
                meta_name = next(n for n in names if n.endswith('.dist-info/METADATA'))
                metadata = zf.read(meta_name).decode('utf-8')
                self.assertTrue(any(n.endswith('.dist-info/licenses/LICENSE') or n.endswith('.dist-info/LICENSE')
                                    for n in names), names)
            summary = re.search(r'^Summary: (.*)$', metadata, re.M)
            self.assertTrue(summary and summary.group(1).strip(), metadata[:400])
            self.assertRegex(metadata, r'(?m)^License(-Expression)?: MIT$')
            self.assertIn('Project-URL: Homepage, https://github.com/jkeaney/agents-agent', metadata)


class PublicDocsTests(HermeticTestCase):
    """The public aa docs: non-destructive migration and honest release wording."""

    def text(self, rel):
        return (ROOT / rel).read_text(encoding='utf-8')

    def test_migration_is_non_destructive_and_names_old_distribution(self):
        doc = self.text('docs/install-and-update.md')
        section = doc.split('## Migrating from `ap`')[1].split('\n## ')[0]
        self.assertNotRegex(section, r'(?i)pipx uninstall|plugin uninstall|\brm -rf|marketplace remove')
        self.assertIn('CLAUDE_CONFIG_DIR', section)
        self.assertIn('| pipx package (Git install) | `agent-pipeline` | `agents-agent` |', section)
        self.assertIn('.agent-pipeline.toml', section)
        self.assertIn('AP_*', section)

    def test_release_wording_does_not_claim_publication(self):
        combined = '\n'.join(self.text(r) for r in ('README.md', 'docs/install-and-update.md', 'docs/release-process.md'))
        self.assertIn('pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.2', combined)
        self.assertRegex(combined, r'not (created or )?published')
        release = self.text('docs/release-process.md')
        self.assertIn('only the pushed tag does', release)
        self.assertIn('with that approval', release)

    def test_docs_have_no_personal_paths(self):
        for rel in ('README.md', 'SECURITY.md', 'docs/install-and-update.md', 'docs/release-process.md'):
            text = self.text(rel)
            self.assertNotIn('/home/', text, rel)
            self.assertNotIn('/workspaces/', text.replace('/workspaces/demo/', ''), rel)  # historical transcript path
            self.assertNotRegex(text, r'[\w.]+@[\w.]+\.(com|org|software)', rel)
