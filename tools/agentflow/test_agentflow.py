#!/usr/bin/env python3
"""Тесты agentflow: python3 -I tools/agentflow/test_agentflow.py"""
import importlib.util
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

SOURCE = Path(__file__).with_name('agentflow.py')
LOADER = importlib.util.spec_from_file_location('agentflow', SOURCE)
agentflow = importlib.util.module_from_spec(LOADER)
LOADER.loader.exec_module(agentflow)
Fail = agentflow.Fail

DOC = '''# Title
intro
## 1. Первый
### 1.1. Подраздел
```bash
# не заголовок
## 9. тоже нет
```
текст 1.1
### 1.2. Ещё
текст 1.2
## 2. Второй
```
### 2.1. В блоке
```
текст 2
## 3. Третий
текст 3
'''

PLAN_DOC = '''# Plan

**Goal:** x

## Global Constraints

- a

### Task 1: First

**Files:**
- Create: `a.py`

```bash
git commit -m "x"
```

---

### Task 2: Second

text 2

---

## Stage 1 Definition of Done

- done
'''


def sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def make_zip(path, entries, links=()):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
        for name, target in links:
            entry = zipfile.ZipInfo(name)
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, target)


def write(root, files):
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def git(repo, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args],
                          cwd=repo, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


class Parse(unittest.TestCase):
    def test_tasks_from_titles(self):
        for title, expected in [('[Stage 1 / Python] Tasks 1–4: каркас', [1, 2, 3, 4]),
                                ('Tasks 8–12, 15: JSON-RPC', [8, 9, 10, 11, 12, 15]),
                                ('Tasks 5–7: Scheduler, ReminderService', [5, 6, 7]),
                                ('Fix Task 3 and 5 of plan', [3, 5]),
                                ('[Web stand] Автотесты и интеграция', [])]:
            with self.subTest(title=title):
                self.assertEqual(agentflow.parse_tasks(title), expected)
        self.assertEqual(agentflow.parse_tasks('- Task 1: a\n- Task 3: b'), [1, 3])

    def test_branch_name(self):
        self.assertEqual(agentflow.branch_name(4, [1, 2, 3, 4]), 'issue-4-tasks-1-4')
        self.assertEqual(agentflow.branch_name(6, [8, 9, 10, 11, 12, 15]), 'issue-6-tasks-8-12-15')
        self.assertEqual(agentflow.branch_name(8, []), 'issue-8')

    def test_spec_refs_and_deps(self):
        self.assertEqual(agentflow.parse_spec_refs('спека §8–§10.4'), [('8', '10.4')])
        self.assertEqual(agentflow.parse_spec_refs('§4.2, §6.4, §12.'), [('4.2', None), ('6.4', None), ('12', None)])
        self.assertEqual(agentflow.parse_deps('Зависит от #4 (Tasks 1–4).'), [4])
        self.assertEqual(agentflow.parse_deps('Зависит от #4–#6.'), [4, 5, 6])
        self.assertEqual(agentflow.parse_deps('Независима от #4–#7.'), [])

    def test_parse_ints(self):
        self.assertEqual(agentflow.parse_ints('1-4,7'), [1, 2, 3, 4, 7])
        with self.assertRaises(Fail):
            agentflow.parse_ints('abc')

    def test_mentioned_paths(self):
        body = 'смотри `src/assistantd/` и `tests/test_core.py`, потом `PYTHONPATH=src python3 -m unittest` и `reminders.*`'
        self.assertEqual(agentflow.mentioned_paths(body), ['src/assistantd/', 'tests/test_core.py'])


class Sections(unittest.TestCase):
    def test_headings_inside_fences_are_ignored(self):
        sections, _ = agentflow.parse_sections(DOC)
        by = {section.number: section for section in sections}
        self.assertEqual([section.number for section in sections], [None, '1', '1.1', '1.2', '2', '3'])
        self.assertEqual((by['1'].start, by['1'].end), (2, 11))
        self.assertEqual((by['1.1'].start, by['1.1'].end), (3, 9))
        self.assertEqual((by['3'].start, by['3'].end), (16, 19))

    def test_spec_range_and_bare_section(self):
        parts, ranges, missing = agentflow.spec_parts(DOC, [('1.1', None), ('2', '3')])
        self.assertEqual((ranges, missing), ({'section-1.1': (4, 9), 'section-2-3': (12, 19)}, []))
        self.assertIn('текст 1.1', parts['section-1.1'])
        self.assertNotIn('текст 1.2', parts['section-1.1'])
        self.assertIn('текст 2', parts['section-2-3'])
        self.assertIn('текст 3', parts['section-2-3'])
        self.assertEqual(agentflow.spec_parts(DOC, [('7', None)])[2], ['§7'])
        self.assertEqual(list(agentflow.spec_parts(DOC, [])[1]), ['full'])

    def test_plan_parts(self):
        parts, ranges, missing = agentflow.plan_parts(PLAN_DOC, [1, 3])
        self.assertEqual((ranges, missing), ({'header': (1, 8), 'task-1': (9, 19), 'dod': (26, 29)}, [3]))
        self.assertTrue(parts['header'].endswith('- a'))
        self.assertTrue(parts['task-1'].endswith('```'))
        self.assertNotIn('Task 2', parts['task-1'])
        self.assertIn('- done', parts['dod'])


class Scan(unittest.TestCase):
    def test_dedupe_keeps_one_of_each(self):
        found = agentflow.scan_text('a.py', "path = '/home/someone/x'\n")
        self.assertEqual(len(agentflow.dedupe(found * 3)), len(found))

    def rules(self, line):
        return {found.rule for found in agentflow.scan_line('x.py', 1, line)}

    def test_high_confidence_secrets(self):
        for rule, line in [('telegram-bot-token', "token = '123456789:" + 'A' * 35 + "'"),
                           ('private-key', '-----BEGIN RSA PRIVATE KEY-----'),
                           ('openai-key', "key = 'sk-" + 'a' * 30 + "'"),
                           ('github-token', 'token = "ghp_' + 'a' * 36 + '"'),
                           ('tailscale-key', "'tskey-auth-abcdef123456'")]:
            with self.subTest(rule=rule):
                finding = agentflow.scan_line('x.py', 1, line)[0]
                self.assertEqual((finding.rule, finding.severity, finding.path, finding.line),
                                 (rule, 'HIGH', 'x.py', 1))
                self.assertNotIn(line.strip("'\""), finding.fragment)

    def test_examples_are_not_flagged(self):
        for line in ['allowed_user_ids: [100000001]', 'bind = "127.0.0.1"', 'cidr = "100.64.0.0/10"',
                     'ip = "192.168.1.10"', 'path = "/home/user/.config/assistantd"', 'mail = "admin@example.com"',
                     'token = "example-token-for-tests"', 'digest = "' + '0123456789abcdef' * 4 + '"',
                     '[plan](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/plan.md)',
                     'config_hash = "a" * 64']:
            with self.subTest(line=line):
                self.assertEqual(self.rules(line), set())

    def test_review_items(self):
        for rule, line in [('home-path', "path = '/home/someone/x'"),
                           ('email', "contact = 'ivan.petrov@corp.example.ru'"),
                           ('ipv4', "peer = '100.101.102.103'"),
                           ('telegram-user-id', 'allowed_user_ids: [987654321]'),
                           ('long-hex', "expected = '" + '0123456789abcdef' * 3 + "'"),
                           ('assigned-secret', "api_token = '" + 'q' * 40 + "'"),
                           ('jwt', 'auth = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiMTIzNDU2Nzg5MH0.abcdefghijklmnop"')]:
            with self.subTest(rule=rule):
                self.assertIn(rule, self.rules(line))


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)


class Extract(Sandbox):
    def test_normal_archive(self):
        source, out = self.base / 'result.zip', self.base / 'out'
        make_zip(source, [('project/src/a.py', b'print(2)\n'), ('project/RESULT.md', b'# RESULT\n'), ('empty/', b'')])
        self.assertEqual(sorted(agentflow.safe_extract(source, out)), ['project/RESULT.md', 'project/src/a.py'])
        self.assertEqual((out / 'project/src/a.py').read_bytes(), b'print(2)\n')
        with self.assertRaises(FileExistsError):
            agentflow.safe_extract(source, out)
        (self.base / 'notzip.zip').write_bytes(b'nope')
        with self.assertRaises(Fail):
            agentflow.safe_extract(self.base / 'notzip.zip', self.base / 'out2')

    def test_rejects_dangerous_entries(self):
        outside = self.base / 'outside.txt'
        evil = Path('/tmp/agentflow-evil.txt')
        for label, build in [('traversal', lambda z: make_zip(z, [('../outside.txt', b'pwned')])),
                             ('absolute', lambda z: make_zip(z, [(str(evil), b'pwned')])),
                             ('backslash', lambda z: make_zip(z, [('..\\outside.txt', b'pwned')])),
                             ('symlink', lambda z: make_zip(z, [('ok.txt', b'ok')], links=[('link.txt', '/etc/passwd')])),
                             ('bomb', lambda z: make_zip(z, [('zeros.bin', bytes(4 << 20))])),
                             ('duplicate', lambda z: make_zip(z, [('a.txt', b'1'), ('a.txt', b'2')])),
                             ('file-dir clash', lambda z: make_zip(z, [('a', b'1'), ('a/b', b'2')]))]:
            with self.subTest(label=label):
                source = self.base / f'{label}.zip'
                build(source)
                out = self.base / f'out-{label}'
                with self.assertRaises(Fail):
                    agentflow.safe_extract(source, out)
                self.assertFalse(outside.exists())
                self.assertFalse(evil.exists())

    def test_classify(self):
        root = self.base / 'res'
        write(root, {'pyproject.toml': b'name = "x"\n', 'src/a.py': b'print(2)\n', 'RESULT.md': b'# RESULT\n',
                     'tests/test_a.py': b'import unittest\n', 'README.md': b'new readme\n', 'src/b.py': b'print(3)\n',
                     '.env': b'TOKEN=1\n', '.github/workflows/ci.yml': b'x\n', 'img.png': b'\x89PNG\x00\x00',
                     'node_modules/pkg/index.js': b'x\n', 'src/__pycache__/a.cpython-314.pyc': b'',
                     'systemd/assistantd.service': b'[Unit]\n'})
        packet = {'pyproject.toml': sha(b'name = "x"\n'), 'src/a.py': sha(b'print(1)\n')}
        base = {'README.md': sha(b'old readme\n'), 'src/b.py': sha(b'print(3)\n')}

        def shape(**options):
            return sorted((act, rel) for act, rel, _, _ in agentflow.classify(root, packet, base, **options))

        self.assertEqual(shape(), [('apply', 'src/a.py'), ('apply', 'systemd/assistantd.service'), ('apply', 'tests/test_a.py'),
                                   ('flag', '.env'), ('flag', '.github/workflows/ci.yml'), ('flag', 'README.md'),
                                   ('flag', 'img.png'), ('result', 'RESULT.md')])
        relaxed = shape(allow_outside=True)
        self.assertIn(('apply', 'README.md'), relaxed)
        self.assertNotIn(('apply', '.github/workflows/ci.yml'), relaxed)
        self.assertEqual(shape()[0][0], 'apply')

    def test_wrapper_is_stripped(self):
        root = self.base / 'res'
        write(root, {'project/src/a.py': b'print(2)\n', 'project/RESULT.md': b'# RESULT\n'})
        decisions = agentflow.classify(root, {'src/a.py': sha(b'print(1)\n')}, {})
        self.assertEqual([(act, rel, path.relative_to(root).as_posix()) for act, rel, _, path in decisions],
                         [('result', 'RESULT.md', 'project/RESULT.md'), ('apply', 'src/a.py', 'project/src/a.py')])


class GitPlumbing(Sandbox):
    def test_tree_hash_and_added_lines(self):
        repo = self.base / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q')
        write(repo, {'a.txt': b'one\n'})
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', 'init')
        base = git(repo, 'rev-parse', 'HEAD')
        before = agentflow.tree_hash(repo, base)
        write(repo, {'RESULT.md': b'report\n'})
        self.assertEqual(agentflow.tree_hash(repo, base), before)
        write(repo, {'b.txt': b'new\n'})
        after = agentflow.tree_hash(repo, base)
        self.assertNotEqual(after, before)
        write(repo, {'a.txt': b'changed\n'})
        self.assertNotEqual(agentflow.tree_hash(repo, base), after)
        self.assertEqual(sorted(agentflow.added_lines(repo, base, agentflow.status_map(repo))),
                         [('a.txt', 1, 'changed'), ('b.txt', 1, 'new')])


class TextResult(unittest.TestCase):
    def test_parse_file_blocks(self):
        files = agentflow.parse_file_blocks("""Вот результат.
===== ФАЙЛ: src/assistantd/paths.py =====
```python
import pathlib


def config_home():
    return pathlib.Path.home()
```
===== КОНЕЦ ФАЙЛА =====
===== FILE: RESULT.md =====
# RESULT
- сделано
""")
        self.assertEqual(sorted(files), ['RESULT.md', 'src/assistantd/paths.py'])
        self.assertEqual(files['src/assistantd/paths.py'],
                         'import pathlib\n\n\ndef config_home():\n    return pathlib.Path.home()\n')
        self.assertEqual(files['RESULT.md'], '# RESULT\n- сделано\n')
        self.assertEqual(agentflow.parse_file_blocks('обычный ответ без файлов'), {})

    def test_safe_rel(self):
        self.assertEqual(agentflow.safe_rel('src/a.py'), ['src', 'a.py'])
        for bad in ('../a.py', '/etc/passwd', 'a/../../b', '', 'C:\\x'):
            with self.subTest(bad=bad):
                self.assertIsNone(agentflow.safe_rel(bad))


class Repo(unittest.TestCase):
    def test_repo_parts(self):
        expected = ('https://github.com/Revaks/assistantd', 'https://raw.githubusercontent.com/Revaks/assistantd')
        for remote in ('git@github.com:Revaks/assistantd.git', 'https://github.com/Revaks/assistantd',
                       'https://github.com/Revaks/assistantd.git/'):
            with self.subTest(remote=remote):
                self.assertEqual(agentflow.repo_parts(remote), expected)
        with self.assertRaises(Fail):
            agentflow.repo_parts('/srv/git/assistantd.git')

    def test_file_links(self):
        few = agentflow.file_links(['src/b.py'], ['README.md'], 'https://p/issue-4', 'https://r', 'abc')
        self.assertEqual(few, [('src/b.py', 'https://p/issue-4/src/b.py'), ('README.md', 'https://r/blob/abc/README.md')])
        many = agentflow.file_links([], [f'src/core/f{k}.ts' for k in range(16)], 'https://p/issue-4', 'https://r', 'abc')
        self.assertEqual(many, [('src/core/ (16 файлов)', 'https://r/tree/abc/src/core')])


class Publish(Sandbox):
    def test_rewrite_packets(self):
        repo, origin = self.base / 'repo', self.base / 'origin.git'
        repo.mkdir()
        git(repo, 'init', '-q')
        git(repo, 'config', 'user.name', 't')
        git(repo, 'config', 'user.email', 't@example.com')
        origin.mkdir()
        git(origin, 'init', '-q', '--bare')
        git(repo, 'remote', 'add', 'origin', str(origin))
        write(repo, {'README.md': b'x\n'})
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', 'init')
        head = git(repo, 'rev-parse', 'HEAD')
        original, agentflow.REPO = agentflow.REPO, repo
        self.addCleanup(setattr, agentflow, 'REPO', original)
        first, second = self.base / 'first', self.base / 'second'
        write(first, {'BRIEF.md': b'# one\n', 'plan/task-1.md': b'a\n'})
        write(second, {'BRIEF.md': b'# two\n'})
        agentflow.rewrite_packets('issue-4', first, 'first')
        agentflow.rewrite_packets('issue-4', second, 'second')
        agentflow.rewrite_packets('issue-5', first, 'other')
        agentflow.rewrite_packets('issue-4', None, 'remove')
        listing = subprocess.run(['git', '--git-dir', str(origin), 'ls-tree', '-r', '--name-only', agentflow.PACKETS_BRANCH],
                                 check=True, capture_output=True, text=True).stdout.split()
        self.assertEqual(listing, ['issue-5/BRIEF.md', 'issue-5/plan/task-1.md'])
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(repo, 'status', '--porcelain'), '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
