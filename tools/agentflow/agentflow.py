#!/usr/bin/env python3
"""agentflow — конвейер «задача из GitHub → исполнитель → проверка → PR».

Однофайловый инструмент без сторонних зависимостей:

  pack    собрать самодостаточный пакет исполнителя и изолированный worktree
  publish опубликовать пакет в ветке packets — исполнитель открывает его по ссылке
  import  безопасно принять результат: архив из веб-чата или готовый worktree
  verify  ворота: объём изменений, секреты и персональные данные, тесты
  ship    commit + push + PR с отчётом о проверке
  merge   смержить PR по явной команде пользователя и убрать worktree
  status  таблица «задача → ветка → PR → состояние»

Сам ничего не отправляет внешним моделям: исполнителем бывает модель в веб-чате
(пакет открывает по ссылке, архив вкладывает человек), локальный CLI-агент или сабагент. Читает недоверенные
архивы, поэтому запускается в изолированном режиме:

  python3 -I tools/agentflow/agentflow.py <команда> ...
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FLOW = REPO / '.agentflow'
WORKTREES = REPO / '.worktrees'
PLAN = 'docs/superpowers/plans/2026-12-19-local-assistant-stage1.md'
SPEC = 'docs/superpowers/specs/2026-12-19-local-assistant-design.md'
ISSUE_LABEL = 'agent-task'
PACKETS_BRANCH = 'packets'
TOKEN_BUDGET = 80_000
MAX_PACKET_FILE = 300_000
MAX_CHANGED = 400

LIMITS = dict(files=5000, total=200 << 20, file=20 << 20, ratio=1000)
IGNORED = {'.git', '.agentflow', '.worktrees', 'node_modules', '.venv', '__pycache__',
           '.next', '.pytest_cache', '.idea', '.vscode'}
JUNK = ('.pyc', '.pyo', '.db', '.db-wal', '.db-shm', '.tsbuildinfo', '.log', '.zip')
NEVER_APPLIED = ('.github/', '.agents/', '.zcode/', '.gitignore', '.worktrees/', '.agentflow/')
PROTECTED_EDITS = NEVER_APPLIED + ('package-lock.json', 'docs/superpowers/', 'tools/agentflow/')
PYTHON_SCOPE = ('src/assistantd', 'tests', 'pyproject.toml', 'assistantd.service', 'systemd')
WEB_SCOPE = ('src/app', 'src/components', 'src/core', 'src/lib', 'src/db', 'package.json',
             'tsconfig.json', 'eslint.config.mjs', 'next.config.ts', 'postcss.config.mjs',
             'drizzle.config.ts', 'server.mjs', '.env.example')
WEB_TRIGGERS = ('package.json', 'tsconfig.json', 'eslint.config.mjs', 'next.config.ts')
HOME_OK = {'user', 'username', 'alice', 'bob', 'example', 'you', 'me'}
WRAP_MARKERS = {'BRIEF.md', 'RESULT.md', 'pyproject.toml', 'package.json', 'README.md', 'src', 'tests', 'docs'}

RULES = tuple((name, re.compile(pattern), severity, kind) for name, pattern, severity, kind in (
    ('telegram-bot-token', r'\b\d{8,10}:[A-Za-z0-9_-]{35}\b', 'HIGH', None),
    ('private-key', r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----', 'HIGH', None),
    ('openai-key', r'\bsk-[A-Za-z0-9_-]{24,}\b', 'HIGH', None),
    ('github-token', r'\bgh[pousr]_[A-Za-z0-9]{30,}\b', 'HIGH', None),
    ('aws-key', r'\bAKIA[0-9A-Z]{16}\b', 'HIGH', None),
    ('tailscale-key', r'\btskey-[a-z]+-[A-Za-z0-9-]{8,}\b', 'HIGH', None),
    ('jwt', r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b', 'MEDIUM', 'jwt'),
    ('assigned-secret', r'''(?i)\b(api_?token|secret|password|passwd|token)\b\s*[:=]\s*(["'])(?P<value>[^"'\s]{16,})\2''', 'MEDIUM', 'secret'),
    ('bearer', r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{24,}', 'MEDIUM', 'jwt'),
    ('long-hex', r'\b[0-9a-fA-F]{40,}\b', 'MEDIUM', 'hex'),
    ('telegram-user-id', r'(?i)(?<![A-Za-z])(user_?ids?|chat_?ids?)\b\D{0,24}?\b(?P<value>\d{6,10})\b', 'MEDIUM', 'tgid'),
    ('ipv4', r'\b(?:\d{1,3}\.){3}\d{1,3}\b', 'MEDIUM', 'ip'),
    ('home-path', r'/home/[A-Za-z0-9_.-]+', 'MEDIUM', 'home'),
    ('email', r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', 'MEDIUM', 'email'),
))

BRIEF_RULES = (
    '- Python ≥ 3.12, пакет `assistantd` в `src/`; таймстемпы — ISO 8601 UTC с миллисекундами и `Z`.',
    '- Токены (`api_token`, `telegram_token`) никогда не попадают в логи, аудит, сообщения об ошибках и YAML.',
    '- `network.http.enabled` по умолчанию `false`; каталог сокета `0700`, сам сокет `0600`.',
    '- Полный список — в разделе «Global Constraints» выдержки из плана; отклоняться от него нельзя.',
)
WEB_WHERE = ('Вам передан архив `packet.zip`. Внутри: `BRIEF.md` (этот файл), выдержки из плана в `plan/`, '
             'выдержки из спецификации в `spec/` и нужные файлы проекта в их репозиторных путях. Других файлов '
             'проекта у вас нет — не выдумывайте их содержимое, а перечислите в `RESULT.md`, чего не хватило.')
LINK_WHERE = ('Работайте в своём рабочем каталоге. Пакет задачи опубликован в репозитории проекта: каталог `issue-{n}` '
              f'ветки `{PACKETS_BRANCH}`. Открывайте файлы только по ссылкам из раздела 2 — каждая ведёт на '
              'небольшой файл; остальной репозиторий читать не нужно, это расходует лимит.')
RESULT_CONTRACT = {
    'zip': ('Верните архив `result-issue-{n}.zip`: новые и изменённые файлы в исходных путях репозитория '
            'и `RESULT.md` в корне. Если интерфейс скачивает весь проект целиком — допустимо, неизменённые '
            'файлы будут отброшены автоматически.'),
    'link': ('Верните результат **текстом в ответе**. Для каждого нового и изменённого файла — отдельный блок:\n\n'
             '```\n===== ФАЙЛ: путь/в/репозитории =====\n<полное содержимое файла целиком, без markdown-ограждений>\n'
             '===== КОНЕЦ ФАЙЛА =====\n```\n\n'
             'Файл `RESULT.md` приведите в том же формате. Неизменённые файлы не повторяйте. '
             'Если интерфейс позволяет скачать архив — приложите его с теми же файлами в исходных путях.'),
    'local': ('Оставьте изменения в рабочем каталоге незакоммиченными и запишите отчёт в файл `RESULT.md` '
              'в его корне (в коммит он не попадёт).'),
}
RESULT_TEMPLATE = (
    '# RESULT — issue #{n}',
    '',
    '## Сделано',
    '- Task 1: … (по каждой задаче плана)',
    '',
    '## Файлы',
    '- путь — создан/изменён',
    '',
    '## Проверки',
    '$ <команда>',
    '<вывод>',
    '',
    '## Не сделано / препятствия',
    '',
    '## Допущения и вопросы',
)
PYTHON_COMMANDS = ('python3 -m venv .venv            # если .venv ещё нет',
                   '.venv/bin/pip install -e .       # зависимости из pyproject.toml',
                   'PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v')
WEB_COMMANDS = ('npm ci                           # если node_modules ещё нет',
                'npx next typegen && npm run typecheck',
                'npm run lint',
                'npm run build')


class Fail(Exception):
    pass


def info(message):
    print(message, flush=True)


def tail(text, count=30):
    lines = text.rstrip('\n').split('\n')
    return '\n'.join(lines[-count:]) if lines != [''] else ''


def run(cmd, cwd=None, check=True, timeout=None, env=None, input=None):
    try:
        done = subprocess.run([str(c) for c in cmd], cwd=cwd, check=False, timeout=timeout, env=env, input=input,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')
    except subprocess.TimeoutExpired:
        raise Fail(f'превышено время ожидания ({timeout}s): {" ".join(map(str, cmd))}')
    except FileNotFoundError:
        raise Fail(f'команда не найдена: {cmd[0]}')
    if check and done.returncode:
        raise Fail(f'код {done.returncode}: {" ".join(map(str, cmd))}\n{tail(done.stdout)}')
    return done


def run_bytes(cmd, cwd=None):
    try:
        return subprocess.run([str(c) for c in cmd], cwd=cwd, check=True, stdout=subprocess.PIPE).stdout
    except subprocess.CalledProcessError as error:
        raise Fail(f'код {error.returncode}: {" ".join(map(str, cmd))}')


def gh_json(*args):
    return json.loads(run(['gh', *args], cwd=REPO).stdout)


def table(rows, header):
    rows = [header, *rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    for k, row in enumerate(rows):
        info('  '.join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
        if k == 0:
            info('-' * (sum(widths) + 2 * (len(widths) - 1)))


def mask(value):
    return value if len(value) <= 8 else value[:5] + '…' + value[-2:]


def est_tokens(text):
    return round(len(text) / 3)


# --- разбор задачи и документов -------------------------------------------------

_TASK_RE = re.compile(r'\bTasks?\s+(\d[\d\s,–\-and]*)')
_SPEC_RE = re.compile(r'§\s*(\d+(?:\.\d+)?)\s*(?:[–—-]\s*§?\s*(\d+(?:\.\d+)?))?')
_DEP_RE = re.compile(r'Зависит от\s+([^\n.]+)')
_PATH_TOKEN = re.compile(r'`([^`\s]+)`')


def parse_ints(text):
    found = set()
    for part in text.replace('–', '-').split(','):
        head = re.match(r'\s*(\d+)\s*(?:-\s*(\d+))?\s*$', part)
        if head:
            a = int(head[1])
            found.update(range(a, max(a, int(head[2] or a)) + 1))
        else:
            raise Fail(f'ожидал список номеров вроде 1-4,7, получено «{text}»')
    return sorted(found)


def parse_tasks(text):
    found = set()
    for chunk in _TASK_RE.findall(text):
        for part in re.split(r',|\band\b', chunk.replace('–', '-')):
            head = re.match(r'\s*(\d+)\s*(?:-\s*(\d+))?', part)
            if head:
                a = int(head[1])
                found.update(range(a, max(a, int(head[2] or a)) + 1))
    return sorted(found)


def parse_spec_refs(text):
    return [(a, b or None) for a, b in _SPEC_RE.findall(text)]


def parse_deps(text):
    found = set()
    for chunk in _DEP_RE.findall(text):
        for number, end in re.findall(r'#(\d+)\s*(?:[–-]\s*#?(\d+))?', chunk):
            a = int(number)
            found.update(range(a, max(a, int(end or a)) + 1))
    return sorted(found)


def mentioned_paths(body):
    paths = []
    for token in _PATH_TOKEN.findall(body):
        if token.startswith(('docs/superpowers/', PLAN, SPEC)):
            continue
        if not re.fullmatch(r'[\w.@*/{}\-]+', token):
            continue
        if '/' in token or token.endswith(('.py', '.md', '.toml', '.json', '.yml', '.yaml', '.service', '.ts', '.tsx', '.mjs')):
            paths.append(token)
    return paths


@dataclass
class Section:
    level: int
    heading: str
    number: str | None
    start: int
    end: int


def parse_sections(text):
    """Разделы markdown по заголовкам; заголовки внутри ```-блоков не считаются."""
    lines = text.split('\n')
    heads, fence = [], None
    for i, line in enumerate(lines):
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        head = re.match(r'^(#{1,6})\s+(.*?)\s*#*\s*$', line)
        if head:
            heads.append((i, len(head[1]), head[2].strip()))
    sections, position = [], {}
    for k, (i, level, heading) in enumerate(heads):
        end = next((i2 for i2, level2, _ in heads[k + 1:] if level2 <= level), len(lines))
        number = re.match(r'(\d+(?:\.\d+)?)\.?\s', heading)
        section = Section(level, heading, number[1] if number else None, i, end)
        position[id(section)] = len(sections)
        sections.append(section)
    return sections, position


def clean(lines):
    chunk = list(lines)
    while chunk and chunk[-1].strip() in ('', '---'):
        chunk.pop()
    return '\n'.join(chunk)


def plan_parts(text, tasks):
    """Выдержки из плана: шапка с Global Constraints, нужные Task и Definition of Done."""
    lines = text.split('\n')
    sections, _ = parse_sections(text)
    first = next((s for s in sections if re.match(r'Task \d+\b', s.heading)), None)
    if first is None:
        raise Fail('в плане не найден ни один раздел «Task N»')
    parts = {'header': clean(lines[:first.start])}
    ranges = {'header': (1, first.start)}
    missing = []
    for n in tasks:
        section = next((s for s in sections if re.match(rf'Task {n}\b', s.heading)), None)
        if section is None:
            missing.append(n)
            continue
        parts[f'task-{n}'] = clean(lines[section.start:section.end])
        ranges[f'task-{n}'] = (section.start + 1, section.end)
    dod = next((s for s in sections if s.heading.startswith('Stage 1 Definition of Done')), None)
    if dod is not None:
        parts['dod'] = clean(lines[dod.start:dod.end])
        ranges['dod'] = (dod.start + 1, dod.end)
    return parts, ranges, missing


def spec_parts(text, refs):
    """Выдержки из спеки по ссылкам §; без ссылок — вся спека."""
    lines = text.split('\n')
    if not refs:
        return {'full': text}, {'full': (1, len(lines))}, []
    sections, position = parse_sections(text)
    by_num = {s.number: s for s in sections if s.number}
    spans, missing = [], []
    for a, b in refs:
        if a not in by_num or (b and b not in by_num):
            missing.append(f'§{a}' + (f'–§{b}' if b else ''))
            continue
        first, last = by_num[a], by_num[b or a]
        spans.append(sorted((position[id(first)], position[id(last)])))
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    parts, ranges = {}, {}
    for lo, hi in merged:
        start, last = sections[lo], sections[hi]
        key = f'section-{start.number}' + (f'-{last.number}' if hi != lo else '')
        parts[key] = clean(lines[start.start:last.end])
        ranges[key] = (start.start + 1, last.end)
    return parts, ranges, missing


# --- сканер секретов и персональных данных --------------------------------------

@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    path: str
    line: int
    fragment: str


def _ip_is_example(ip):
    a, b, c, _ = (int(x) for x in ip.split('.'))
    return (a in (0, 10, 127) or a >= 224 or (a, b) == (169, 254) or (a, b) == (192, 168)
            or (a == 172 and 16 <= b <= 31) or (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113)))


def _is_example(kind, match, line):
    if kind is None or kind == 'jwt':
        return False
    value = match['value'] if 'value' in match.re.groupindex else match[0]
    lower = value.lower()
    if kind == 'secret':
        return any(word in lower for word in ('example', 'test', 'placeholder', 'xxxx', 'your-', 'change', 'dummy', 'sample', 'fake')) \
            or value.startswith(('$', '<', '{'))
    if kind == 'hex':
        in_link = bool(re.search(r'github\.com/\S+/(blob|tree|commit)/$', line[:match.start()]))
        return in_link or bool(re.search(r'(?i)sha-?256|sha-?1\b|checksum|digest|integrity', line)) or len(set(value)) < 3
    if kind == 'tgid':
        return value == '100000001' or len(set(value)) == 1
    if kind == 'ip':
        if line[match.end():match.end() + 1] == '/':
            return True
        return _ip_is_example(value)
    if kind == 'home':
        return value.removeprefix('/home/') in HOME_OK
    if kind == 'email':
        return bool(re.search(r'(?i)@(example\.(com|org|net)|localhost|test|invalid|noreply\.github\.com)$', lower)) \
            or bool(re.match(r'(?i)(test|example|user|foo|admin)@', lower))
    return False


def scan_line(path, number, line):
    found = []
    for rule, pattern, severity, kind in RULES:
        for match in pattern.finditer(line):
            if _is_example(kind, match, line):
                continue
            value = match['value'] if 'value' in match.re.groupindex else match[0]
            found.append(Finding(rule, severity, path, number, mask(value)))
    return found


def scan_text(path, text):
    found = []
    for number, line in enumerate(text.split('\n'), 1):
        found += scan_line(path, number, line)
    return dedupe(found)


def dedupe(found):
    """Убрать повторные одинаковые срабатывания, сохранив порядок."""
    return list(dict.fromkeys(found))


# --- приём результата -----------------------------------------------------------

def _zip_name(entry):
    name = entry.filename
    if not entry.flag_bits & 0x800:
        try:
            name = name.encode('cp437').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def safe_extract(source, dest):
    """Распаковать архив в новый пустой каталог; одна опасная запись — отказ целиком."""
    dest.mkdir(parents=True, exist_ok=False)
    if not zipfile.is_zipfile(source):
        raise Fail(f'не ZIP-архив: {source}')
    written, total, seen = [], 0, set()
    with zipfile.ZipFile(source) as archive:
        infos = archive.infolist()
        if len(infos) > LIMITS['files']:
            raise Fail(f'слишком много записей в архиве: {len(infos)}')
        for entry in infos:
            name = _zip_name(entry)
            mode = entry.external_attr >> 16
            # Python zipfile пишет только биты прав без типа файла, поэтому пустой тип — норма.
            if entry.flag_bits & 0x1 or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise Fail(f'недопустимая запись в архиве: {name}')
            if entry.file_size > LIMITS['file'] or entry.compress_size * LIMITS['ratio'] < entry.file_size:
                raise Fail(f'подозрительный размер у записи: {name}')
            parts = [part for part in name.replace('\\', '/').split('/') if part not in ('', '.')]
            if name.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', name) or '..' in parts:
                raise Fail(f'недопустимый путь в архиве: {name}')
            if not parts:
                continue
            target = dest.joinpath(*parts)
            if target in seen:
                raise Fail(f'дублирующаяся запись в архиве: {name}')
            seen.add(target)
            total += entry.file_size
            if total > LIMITS['total']:
                raise Fail('архив распаковывается больше 200 МБ')
            try:
                if name.endswith('/') or stat.S_ISDIR(mode):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with archive.open(entry) as src, open(target, 'xb') as dst:
                    while chunk := src.read(1 << 16):
                        size += len(chunk)
                        if size > entry.file_size:
                            raise Fail(f'реальный размер больше заявленного: {name}')
                        dst.write(chunk)
                if size != entry.file_size:
                    raise Fail(f'не совпадает размер файла: {name}')
            except OSError as error:
                raise Fail(f'не удалось распаковать запись {name}: {error}') from None
            written.append(target.relative_to(dest).as_posix())
    return written


def strip_wrapper(files):
    """Убрать обёртку вида download/project/, которую добавляет интерфейс чата."""
    for _ in range(3):
        tops = {rel.split('/')[0] for rel, _ in files if '/' in rel}
        if len(tops) != 1:
            break
        top = tops.pop()
        inner = {rel.split('/')[1] for rel, _ in files if rel.startswith(top + '/')}
        if top in WRAP_MARKERS or not inner & WRAP_MARKERS:
            break
        files = [(rel[len(top) + 1:], path) for rel, path in files]
    return files


def _decide(rel, note, allow_outside, outside=False):
    if rel.startswith(NEVER_APPLIED):
        return 'flag', rel, note + ' — защищённый путь, применять вручную'
    if outside and not allow_outside:
        return 'flag', rel, note + ' (повторите с --allow-outside, чтобы применить)'
    return 'apply', rel, note


def classify(root, packet, base_hashes, allow_outside=False):
    """Решить по каждому файлу результата: apply, result или flag (применять только вручную)."""
    files = []
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root)
        if not path.is_dir() and not set(rel.parts[:-1]) & IGNORED and not path.name.endswith(JUNK) and path.name != '.DS_Store':
            files.append((rel.as_posix(), path))
    decisions = []
    for rel, path in strip_wrapper(files):
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if rel in packet and sha == packet[rel]:
            continue
        base = base_hashes(rel) if callable(base_hashes) else base_hashes.get(rel)
        if rel == 'RESULT.md':
            decisions.append(('result', rel, 'отчёт исполнителя', path))
        elif b'\0' in data[:8192]:
            decisions.append(('flag', rel, 'бинарный файл — применять вручную', path))
        elif len(data) > 2 << 20:
            decisions.append(('flag', rel, 'больше 2 МБ', path))
        elif path.name.startswith('.env') and path.name != '.env.example':
            decisions.append(('flag', rel, 'файл окружения — возможные секреты', path))
        elif rel in packet:
            decisions.append((*_decide(rel, 'изменён', allow_outside), path))
        elif base is not None and sha != base:
            decisions.append((*_decide(rel, 'изменён файл, которого не было в пакете', allow_outside, True), path))
        elif base is None:
            decisions.append((*_decide(rel, 'новый файл', allow_outside), path))
    return decisions


# --- git, состояние, GitHub -----------------------------------------------------

def flow_dir(number):
    return FLOW / f'issue-{number}'


def load_state(number):
    path = flow_dir(number) / 'state.json'
    if not path.is_file():
        raise Fail(f'нет пакета для #{number}: сначала `pack {number}`')
    return json.loads(path.read_text())


def save_state(state):
    (flow_dir(state['issue']) / 'state.json').write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n')


def fetch_issue(number):
    data = gh_json('issue', 'view', str(number), '--json', 'number,title,body,state,labels,url')
    return dict(number=data['number'], title=data['title'], body=data.get('body') or '', state=data['state'],
                url=data['url'], labels=sorted(label['name'] for label in data['labels']))


def branch_name(number, tasks):
    parts, rest = [], list(tasks)
    while rest:
        start = end = rest.pop(0)
        while rest and rest[0] == end + 1:
            end = rest.pop(0)
        parts.append(f'{start}-{end}' if end > start else str(start))
    return f'issue-{number}' + ('-tasks-' + '-'.join(parts) if parts else '')


def ensure_ignored():
    FLOW.mkdir(exist_ok=True)
    WORKTREES.mkdir(exist_ok=True)
    missing = [d.name for d in (FLOW, WORKTREES) if run(['git', 'check-ignore', '-q', str(d)], cwd=REPO, check=False).returncode]
    if missing:
        raise Fail('каталоги не игнорируются git — добавьте их в .gitignore: ' + ', '.join(missing))


def ensure_worktree(branch, path, base):
    if path.exists():
        return
    exists = run(['git', 'show-ref', '--verify', '--quiet', f'refs/heads/{branch}'], cwd=REPO, check=False).returncode == 0
    run(['git', 'worktree', 'add', *([] if exists else ['-b', branch]), path, branch if exists else base], cwd=REPO)


def show(base, path):
    return run_bytes(['git', 'show', f'{base}:{path}'], cwd=REPO)


def tracked(rev):
    names = run_bytes(['git', 'ls-tree', '-r', '--name-only', '-z', rev], cwd=REPO).decode().split('\0')
    return [name for name in names if name]


def status_map(worktree):
    out = run(['git', 'status', '--porcelain=v1', '-z', '-uall'], cwd=worktree).stdout
    return {entry[3:]: entry[:2] for entry in out.split('\0') if len(entry) >= 4 and entry[2] == ' '}


def tree_hash(worktree, base):
    """Отпечаток незакоммиченных изменений: проверить, что после verify ничего не поменялось."""
    digest = hashlib.sha256()
    for path, status in sorted(status_map(worktree).items()):
        if path == 'RESULT.md':
            continue
        digest.update(f'{status} {path}\0'.encode())
        if status == '??' and (worktree / path).is_file():
            digest.update((worktree / path).read_bytes())
    digest.update(run(['git', 'diff', base, '--', '.', ':(exclude)RESULT.md'], cwd=worktree).stdout.encode())
    return digest.hexdigest()[:16]


def added_lines(worktree, base, statuses):
    """Строки (путь, номер, текст), добавленные относительно base."""
    diff = run(['git', '-c', 'core.quotepath=false', 'diff', '-U0', base, '--', '.', ':(exclude)RESULT.md'], cwd=worktree).stdout
    path, number = None, 0
    for line in diff.split('\n'):
        if line.startswith('+++ '):
            path = line[6:] if line.startswith('+++ b/') else line[4:]
        elif line.startswith('@@'):
            head = re.match(r'@@ -\d+(?:,\d+)? \+(\d+)', line)
            number = int(head[1]) if head else 0
        elif line.startswith('+') and path:
            yield path, number, line[1:]
            number += 1
    for name, status in sorted(statuses.items()):
        if status == '??' and name != 'RESULT.md':
            text = (worktree / name).read_bytes().decode('utf-8', errors='replace')
            for number, line in enumerate(text.splitlines(), 1):
                yield name, number, line


def expand(paths, names):
    known, out = set(names), []
    for path in sorted(set(paths)):
        path = path.rstrip('/')
        if path in known:
            out.append(path)
        else:
            out.extend(name for name in names if name.startswith(path + '/'))
    return sorted(set(out))


def packet_files(labels, body, extra, names):
    wanted = ['README.md', *mentioned_paths(body), *extra]
    if 'python' in labels:
        wanted += PYTHON_SCOPE
    if 'web' in labels:
        wanted += WEB_SCOPE
    return expand(wanted, names)


def scope_for(labels):
    may, must_not = [], []
    if 'python' in labels:
        may += ['`src/assistantd/**`, `tests/**`', '`pyproject.toml`, `assistantd.service`, `systemd/**`']
        must_not += ['веб-стенд: `src/app/**`, `src/components/**`, `src/core/**`, `src/lib/**`, `src/db/**`, `package.json`, `package-lock.json`, `server.mjs`']
    if 'web' in labels:
        may += ['веб-стенд: `src/app/**`, `src/components/**`, `src/core/**`, `src/lib/**`, `src/db/**`',
                'тесты веб-стенда (рядом с кодом или в `tests/web/**`), `package.json` (скрипты и devDependencies), `tsconfig.json`, `eslint.config.mjs`']
        must_not += ['Python-демон: `src/assistantd/**`, `tests/test_*.py`', '`package-lock.json` руками (только через `npm install`)']
    if not may:
        may = ['только файлы, названные в тексте задачи']
    must_not += ['`.github/**`, `.agents/**`, `.gitignore`, `tools/**`', 'документы (`*.md`), если задача прямо их не требует']
    return may, must_not


def commands_for(labels, web, worktree=''):
    lines = []
    if 'python' in labels:
        lines += list(PYTHON_COMMANDS)
    if 'web' in labels:
        lines += list(WEB_COMMANDS)
    if not lines:
        lines = ['<команда проверки из текста задачи>']
    return lines if web else [f'cd {str(worktree)!r}'] + lines


def expected_for(labels):
    notes = []
    if 'python' in labels:
        notes.append('тесты зелёные, существующие `tests/test_core.py` и `tests/test_audit.py` продолжают проходить')
    if 'web' in labels:
        notes.append('typecheck, lint и сборка без ошибок, новые тесты идут без PostgreSQL и сети')
    return 'Ожидается: ' + ('; '.join(notes) or 'команды из текста задачи выполнены') + '; критерии готовности из текста задачи выполнены.'


def render_brief(c, mode):
    """mode: local — worktree, zip — архив вкладывает человек, link — пакет опубликован в репозитории."""
    def doc(kind, key):
        if mode == 'zip':
            return f'`{kind}/{key}.md`'
        if mode == 'link':
            return f'[{kind}/{key}.md]({c["packet_url"]}/{kind}/{key}.md)'
        start, end = c['ranges'][(kind, key)]
        return f'`{PLAN if kind == "plan" else SPEC}`, строки {start}–{end}'

    def previous():
        if mode == 'zip':
            return '`PREVIOUS_RESULT.md`'
        if mode == 'link':
            return f'[PREVIOUS_RESULT.md]({c["packet_url"]}/PREVIOUS_RESULT.md)'
        return f'`{c["previous_path"]}`'

    n = c['number']
    read = [f'План: цель, архитектура, стек, Global Constraints и Review Focus — {doc("plan", "header")}.']
    if c.get('previous'):
        read.insert(1, 'Отчёт предыдущего исполнителя — часть задачи уже сделана, не переделывайте её, а продолжайте '
                       f'с незаконченного: {previous()}.')
    read += [f'План, Task {t} — {doc("plan", f"task-{t}")}.' for t in c['tasks']]
    if ('plan', 'dod') in c['ranges']:
        read.append(f'План, Stage 1 Definition of Done — {doc("plan", "dod")}.')
    read += [f'Спека, §{key.removeprefix("section-").replace("-", "–§")} — {doc("spec", key)}.' for key in c['spec']]
    if mode == 'link':
        read.append(f'Файлы проекта ({len(c["file_links"])}): '
                    + ', '.join(f'[{name}]({url})' for name, url in c['file_links']) + '.')
    where = {
        'zip': WEB_WHERE,
        'link': LINK_WHERE.format(n=n),
    }.get(mode, f'Единственный каталог, который можно менять: `{c["worktree"]}` — изолированный git worktree '
                f'в ветке `{c["branch"]}`; файлы проекта лежат в нём в обычных путях.')
    network = ('кроме открытия ссылок из этого брифа и установки зависимостей' if mode == 'link'
               else 'кроме установки зависимостей в `.venv` или `node_modules` внутри каталога')
    place = {'zip': 'в распакованном каталоге проекта', 'link': 'в своём рабочем каталоге проекта'}.get(mode)
    lines = [
        f'# Задача #{n}: {c["title"]}', '',
        'Вы — исполнитель этой задачи в проекте `assistantd`. Работайте строго по брифу и не расширяйте объём.', '',
        '## 1. Где работать', '', where, '',
        'Запрещено: выходить за пределы рабочего каталога; выполнять `git commit`, `git push`, менять ветки '
        '(шаги «Commit» в плане пропускайте — коммит и PR делает конвейер); обращаться к сети, '
        f'{network}; добавлять личные данные, токены, пароли, пути вида `/home/<имя>`.', '',
        '## 2. Прочитать сначала', '',
        *[f'{k}. {item}' for k, item in enumerate(read, 1)], '',
        '## 3. Объём', '',
        'Можно создавать и менять:', *[f'- {item}' for item in c['may']], '',
        'Не трогать:', *[f'- {item}' for item in c['must_not']], '',
        f'Задачи плана в этом куске: {", ".join(f"Task {t}" for t in c["tasks"]) or "не выделены — ориентируйтесь на текст задачи ниже"}.', '',
        '## 4. Жёсткие ограничения', '', *BRIEF_RULES, '',
        '## 5. Критерий готовности', '',
        f'Выполните команды{(" " + place) if place else ""} и приведите их вывод в `RESULT.md`:', '',
        '```sh', *c['commands'], '```', '',
        c['expected'], '',
        '## 6. Порядок работы', '',
        'Выполняйте задачи плана по порядку. После каждой задачи прогоняйте тесты и дописывайте итог в `RESULT.md`. '
        'Если понимаете, что не успеваете выполнить всё, остановитесь на границе задачи и честно опишите, что осталось. '
        'Никогда не ослабляйте и не удаляйте тест, чтобы получить зелёный результат.', '',
        '## 7. Результат', '',
        RESULT_CONTRACT[mode].format(n=n), '',
        '```markdown', *[row.format(n=n) for row in RESULT_TEMPLATE], '```', '',
        '## 8. Исходная формулировка задачи', '', c['body'], '',
    ]
    return '\n'.join(lines)


def render_packet_text(packet):
    chunks = []
    for path in sorted(p for p in packet.rglob('*') if p.is_file()):
        text = path.read_text(errors='replace').rstrip()
        rel = path.relative_to(packet).as_posix()
        if rel == 'BRIEF.md':
            chunks.append(text)
            continue
        fence = '`' * max(3, 1 + max((len(run) for run in re.findall(r'`+', text)), default=0))
        chunks.append(f'\n\n===== ФАЙЛ: {rel} =====\n{fence}\n{text}\n{fence}')
    return ''.join(chunks) + '\n'


def write_tree(root, files):
    shutil.rmtree(root, ignore_errors=True)
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())


def repo_parts(remote):
    """(адрес на github.com, адрес raw) репозитория из адреса remote."""
    head = re.match(r'(?:git@github\.com:|https?://(?:www\.)?github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$', remote.strip())
    if not head:
        raise Fail(f'не удалось понять адрес репозитория: {remote.strip()}')
    return f'https://github.com/{head[1]}', f'https://raw.githubusercontent.com/{head[1]}'


def repo_urls():
    return repo_parts(run(['git', 'remote', 'get-url', 'origin'], cwd=REPO).stdout)


def file_links(changed, linked, packet_url, web, base):
    """Ссылки для брифа: изменённые в ветке файлы — из пакета, остальные — на фиксацию base."""
    links = [(name, f'{packet_url}/{name}') for name in changed]
    if len(linked) <= 15:
        return links + [(name, f'{web}/blob/{base}/{name}') for name in linked]
    groups = Counter(name.rsplit('/', 1)[0] for name in linked)
    return links + [(f'{folder}/ ({count} файлов)', f'{web}/tree/{base}/{folder}') for folder, count in sorted(groups.items())]


def rewrite_packets(directory, source=None, message=''):
    """Заменить каталог в ветке packets (без source — удалить), не трогая текущий checkout; вернуть коммит."""
    run(['git', 'fetch', '--quiet', 'origin', PACKETS_BRANCH], cwd=REPO, check=False)
    parent = run(['git', 'rev-parse', '--verify', '--quiet', f'origin/{PACKETS_BRANCH}'], cwd=REPO, check=False).stdout.strip()
    git_dir = run(['git', 'rev-parse', '--absolute-git-dir'], cwd=REPO).stdout.strip()
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / 'index'))
        plumbing = ['git', f'--git-dir={git_dir}', f'--work-tree={tmp}']
        run([*plumbing, 'read-tree', parent or '--empty'], cwd=tmp, env=env)
        old = [name for name in run([*plumbing, 'ls-files', '-z', '--', directory], cwd=tmp, env=env).stdout.split('\0') if name]
        if old:
            run([*plumbing, 'update-index', '--force-remove', '-z', '--stdin'], cwd=tmp, env=env, input='\0'.join(old) + '\0')
        if source:
            shutil.copytree(source, Path(tmp) / directory)
            run([*plumbing, 'add', '--force', '--', directory], cwd=tmp, env=env)
        tree = run([*plumbing, 'write-tree'], cwd=tmp, env=env).stdout.strip()
        commit = run([*plumbing, 'commit-tree', tree, '-m', message, *(['-p', parent] if parent else [])],
                     cwd=tmp, env=env).stdout.strip()
    run(['git', 'update-ref', f'refs/heads/{PACKETS_BRANCH}', commit], cwd=REPO)
    run(['git', 'push', '--quiet', 'origin', f'{PACKETS_BRANCH}:{PACKETS_BRANCH}'], cwd=REPO)
    return commit


def url_has_text(url, needle):
    """Правда, если url отдаёт текст с needle; несколько попыток из-за кэша."""
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'agentflow'})
            with urllib.request.urlopen(request, timeout=15) as response:
                if needle in response.read().decode('utf-8', errors='replace'):
                    return True
        except OSError:
            pass
        time.sleep(3)
    return False


def link_prompt(number, url):
    return (f'Ты — исполнитель задачи #{number} проекта assistantd. Открой по ссылке бриф задачи: {url}. В нём — '
            'задание, критерий готовности и ссылки на небольшие выдержки из плана, спецификации и нужные файлы '
            'проекта; читай только их. Выполни задачу строго по брифу, ничего не добавляя сверх объёма. Результат '
            'верни так, как описано в разделе 7 брифа. Если не успеваешь выполнить всё — делай задачи по порядку '
            'и честно перечисли незаконченное.\n')


def cmd_pack(a):
    issue = fetch_issue(a.number)
    if ISSUE_LABEL not in issue['labels']:
        info(f'внимание: у #{a.number} нет метки {ISSUE_LABEL}')
    tasks = parse_ints(a.tasks) if a.tasks else parse_tasks(issue['title'])
    refs = parse_spec_refs(a.spec) if a.spec else parse_spec_refs(issue['body'])
    blocked = [d for d in parse_deps(issue['body']) if d != a.number and fetch_issue(d)['state'] != 'CLOSED']
    if blocked and not a.force:
        raise Fail('задачи-предпосылки ещё не закрыты: ' + ', '.join(f'#{d}' for d in blocked)
                   + '\nнаберите задачу позже или повторите с --force (пакет соберётся от main без их наработок)')
    ensure_ignored()
    run(['git', 'fetch', '--quiet', 'origin', 'main'], cwd=REPO)
    flow = flow_dir(a.number)
    flow.mkdir(exist_ok=True)
    old = load_state(a.number) if (flow / 'state.json').is_file() else {}
    base = old.get('base_commit') or run(['git', 'rev-parse', 'origin/main'], cwd=REPO).stdout.strip()
    branch = old.get('branch') or branch_name(a.number, tasks)
    worktree = WORKTREES / f'issue-{a.number}'
    ensure_worktree(branch, worktree, base)
    labels = set(issue['labels'])
    plan, plan_ranges, missing_tasks = plan_parts(show(base, PLAN).decode(), tasks)
    spec, spec_ranges, missing_spec = spec_parts(show(base, SPEC).decode(), refs)
    extra = [p for p in (a.files or '').split(',') if p]
    status = status_map(worktree)
    content = {name: ((worktree / name).read_bytes() if (worktree / name).is_file() else show(base, name))
               for name in packet_files(labels, issue['body'], extra, sorted(set(tracked(base)) | set(status)))}
    files = [name for name, data in content.items() if name != 'package-lock.json' and len(data) <= MAX_PACKET_FILE
             and 'D' not in status.get(name, '')]
    done_before = any(path != 'RESULT.md' for path in status) and (flow / 'RESULT.md').is_file()
    web, raw = repo_urls()
    packet_url = f'{web}/blob/{PACKETS_BRANCH}/issue-{a.number}'
    ranges = {('plan', key): value for key, value in plan_ranges.items()} | {('spec', key): value for key, value in spec_ranges.items()}
    context = dict(number=a.number, title=issue['title'], worktree=str(worktree), branch=branch, tasks=tasks,
                   spec=list(spec), ranges=ranges, may=scope_for(labels)[0], must_not=scope_for(labels)[1],
                   expected=expected_for(labels), body=issue['body'], previous=done_before, previous_path=str(flow / 'RESULT.md'),
                   packet_url=packet_url,
                   file_links=file_links([n for n in files if n in status], [n for n in files if n not in status], packet_url, web, base))
    context['commands'] = commands_for(labels, False, worktree)
    local_brief = render_brief(context, 'local')
    context['commands'] = commands_for(labels, True)
    zip_brief = render_brief(context, 'zip')
    link_brief = render_brief(context, 'link')
    common = {f'{kind}/{key}.md': text + '\n' for kind, parts in (('plan', plan), ('spec', spec)) for key, text in parts.items()}
    if done_before:
        common['PREVIOUS_RESULT.md'] = (flow / 'RESULT.md').read_text(errors='replace')
    packet, publish = flow / 'packet', flow / 'publish'
    write_tree(packet, common | {'BRIEF.md': zip_brief + '\n'} | {name: content[name] for name in files})
    manifest = {name: hashlib.sha256(content[name]).hexdigest() for name in files}
    write_tree(publish, common | {'BRIEF.md': link_brief + '\n'}
               | {name: content[name] for name in files if name in status})
    findings = dedupe(scan_tree(packet) + scan_text('publish/BRIEF.md', link_brief))
    high = [f for f in findings if f.severity == 'HIGH']
    if high:
        raise Fail('в пакете найдены вероятные секреты — пакет не собран:\n'
                   + '\n'.join(f'  {f.rule}  {f.path}:{f.line}  {f.fragment}' for f in high))
    with zipfile.ZipFile(flow / 'packet.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in packet.rglob('*') if p.is_file()):
            archive.write(path, path.relative_to(packet).as_posix())
    (flow / 'packet.md').write_text(render_packet_text(packet))
    (flow / 'BRIEF.local.md').write_text(local_brief + '\n')
    (flow / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    state = dict(old, issue=a.number, title=issue['title'], url=issue['url'], labels=issue['labels'], tasks=tasks,
                 branch=branch, worktree=str(worktree), base_commit=base, executor=a.executor,
                 created_at=old.get('created_at') or time.strftime('%Y-%m-%d %H:%M:%S'),
                 created_ts=old.get('created_ts') or time.time(), files=len(files), pr=old.get('pr'), status='packed')
    save_state(state)
    info(f'Пакет для #{a.number}: {issue["title"]}')
    info(f'  ветка:     {branch} (от {base[:7]})')
    info(f'  worktree:  {worktree}')
    info(f'  план:      Tasks {", ".join(map(str, tasks)) or "—"}   спека: {", ".join("§" + k.removeprefix("section-").replace("-", "–§") for k in spec) or "—"}')
    for miss in missing_tasks:
        info(f'внимание: в плане нет Task {miss}')
    for miss in missing_spec:
        info(f'внимание: в спеке не найден раздел {miss}')
    for f in findings:
        if f.severity == 'MEDIUM':
            info(f'  на заметку: {f.rule}  {f.path}:{f.line}  {f.fragment}')
    public = {path.relative_to(publish).as_posix(): path.read_text(errors='replace')
             for path in sorted(publish.rglob('*')) if path.is_file()}
    table([(name, str(len(text)), str(est_tokens(text))) for name, text in public.items()], ('опубликовано по ссылке', 'символов', '~токенов'))
    total = sum(len(text) for text in public.values()) + sum(len(content[n].decode('utf-8', errors='replace')) for n in files if n not in status)
    info(f'  пакет ≈{est_tokens(" " * total)} токенов вместе с файлами по ссылкам; архив целиком: {len(files)} файлов, '
         f'≈{est_tokens(render_packet_text(packet))} токенов')
    if a.publish:
        cmd_publish(a)
        return
    tool = Path(__file__).resolve().relative_to(REPO)
    (flow / 'prompt.txt').write_text(
        f'Ты — исполнитель задачи #{a.number} проекта assistantd. К этому сообщению приложен архив packet.zip: в нём '
        'BRIEF.md (задание), выдержки из плана и спецификации и нужные файлы проекта. Прочитай BRIEF.md целиком и '
        'выполни задачу строго по нему, ничего не добавляя сверх объёма. Результат верни так, как описано в разделе 7 '
        f'брифа. Если не успеваешь выполнить всё — делай задачи по порядку и честно перечисли незаконченное.\n')
    info('Дальше:')
    info(f'  веб-чат по ссылке:   python3 -I {tool} publish {a.number}   — опубликует пакет в ветке {PACKETS_BRANCH} и даст ссылку')
    info(f'  веб-чат с файлом:    вложите {flow / "packet.zip"} и вставьте текст из {flow / "prompt.txt"}')
    info(f'  opencode: cd {str(worktree)!r} && opencode run --model opencode/deepseek-v4.1-flash-free --auto '
         f'--title {f"assistantd #{a.number}"!r} --format json "$(cat {str(flow / "BRIEF.local.md")!r})" '
         f'> {str(flow / "run-opencode.jsonl")!r} 2>&1')
    info(f'  сабагент: дайте задание по брифу {flow / "BRIEF.local.md"}; работать в {worktree}')
    info(f'  затем:    python3 -I {tool} verify {a.number}  →  python3 -I {tool} ship {a.number}')


def scan_tree(root):
    return [f for path in sorted(root.rglob('*')) if path.is_file()
            for f in scan_text(path.relative_to(root).as_posix(), path.read_text(errors='replace'))]


def cmd_publish(a):
    state = load_state(a.number)
    flow = flow_dir(a.number)
    if not (flow / 'publish' / 'BRIEF.md').is_file():
        raise Fail(f'нет пакета для #{a.number}: сначала `pack {a.number}`')
    findings = scan_tree(flow / 'publish')
    high = [f for f in findings if f.severity == 'HIGH']
    # Выдержки плана и спеки уже публичны в репозитории; остальное написано исполнителем — смотреть перед публикацией.
    review = [f for f in findings if f.severity == 'MEDIUM' and not f.path.startswith(('plan/', 'spec/'))]
    if high or (review and not a.force):
        hint = '' if high else ' (после ручной проверки повторите с --force)'
        details = '\n'.join(f'  {f.severity} {f.rule}  {f.path}:{f.line}  {f.fragment}' for f in high + review)
        raise Fail('публикация остановлена сканером' + hint + ':\n' + details)
    for f in findings:
        if f.severity == 'MEDIUM' and f not in review:
            info(f'  на заметку: {f.rule}  {f.path}:{f.line}  {f.fragment}')
    web, raw = repo_urls()
    directory = f'issue-{a.number}'
    rewrite_packets(directory, flow / 'publish', f'packets: {directory} — {state["title"]}')
    url = f'{web}/blob/{PACKETS_BRANCH}/{directory}/BRIEF.md'
    if not url_has_text(f'{raw}/{PACKETS_BRANCH}/{directory}/BRIEF.md', f'Задача #{a.number}'):
        info('внимание: ссылка пока не отдаёт бриф (возможно, кэш GitHub) — проверьте её перед отправкой')
    (flow / 'prompt.txt').write_text(link_prompt(a.number, url))
    state.update(packet_url=url, status='published')
    published = sorted(path.relative_to(flow / 'publish').as_posix() for path in (flow / 'publish').rglob('*') if path.is_file())
    state['published'] = published
    save_state(state)
    tool = Path(__file__).resolve().relative_to(REPO)
    info(f'Пакет #{a.number} опубликован в ветке {PACKETS_BRANCH}: {url}')
    info(f'  файлов: {len(published)} — ' + ', '.join(published[:14]) + (', …' if len(published) > 14 else ''))
    info(f'Промпт для чата — {flow / "prompt.txt"}')
    info(f'Ответ исполнителя сохраните в файл (или скачайте архив) и выполните: python3 -I {tool} import {a.number} <файл>')


def forget_packet(number):
    """Убрать пакет задачи из ветки packets; неудача не мешает основному шагу."""
    try:
        rewrite_packets(f'issue-{number}', None, f'packets: remove issue-{number}')
    except Fail as error:
        info(f'  не удалось убрать пакет из ветки {PACKETS_BRANCH}: {error}')


def downloads_dir():
    try:
        return Path(run(['xdg-user-dir', 'DOWNLOAD'], check=False).stdout.strip() or Path.home() / 'Downloads')
    except Fail:
        return Path.home() / 'Downloads'


def newest_result(after_ts):
    folder = downloads_dir()
    found = [path for path in folder.iterdir() if path.is_file() and path.suffix in ('.zip', '.md', '.txt')
             and not path.name.startswith(('packet', 'prompt', 'BRIEF')) and path.stat().st_mtime >= after_ts - 5] \
        if folder.is_dir() else []
    if not found:
        raise Fail(f'в {folder} нет свежих zip/md/txt после сборки пакета — укажите путь к результату явно')
    for path in sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
        info(f'  кандидат: {path.name}  {time.strftime("%d.%m %H:%M:%S", time.localtime(path.stat().st_mtime))}')
    return max(found, key=lambda p: p.stat().st_mtime)


FILE_BLOCK = re.compile(r'^===== +(?:ФАЙЛ|FILE) *: *(.+?) *===== *$', re.M)
FILE_END = re.compile(r'^===== +(?:КОНЕЦ ФАЙЛА|END(?: OF FILE| FILE)?) *===== *$', re.M)


def strip_fence(body):
    lines = body.strip('\n').split('\n')
    if len(lines) >= 2 and re.fullmatch(r'`{3,}[\w+-]*', lines[0].strip()) and re.fullmatch(r'`{3,}', lines[-1].strip()):
        lines = lines[1:-1]
    return '\n'.join(line.rstrip('\r') for line in lines).rstrip('\n') + '\n'


def parse_file_blocks(text):
    """Ответ исполнителя в формате «===== ФАЙЛ: путь =====» → {путь: содержимое}."""
    files = {}
    marks = list(FILE_BLOCK.finditer(text))
    for k, mark in enumerate(marks):
        body = text[mark.end():marks[k + 1].start() if k + 1 < len(marks) else len(text)]
        end = FILE_END.search(body)
        files[mark[1].strip().strip('`"\'')] = strip_fence(body[:end.start()] if end else body)
    return files


def safe_rel(name):
    parts = [part for part in name.replace('\\', '/').split('/') if part not in ('', '.')]
    return None if not parts or '..' in parts or name.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', name) else parts


def cmd_import(a):
    state = load_state(a.number)
    flow = flow_dir(a.number)
    base = state['base_commit']
    packet = json.loads((flow / 'manifest.json').read_text())
    source = Path(a.path).expanduser() if a.path else newest_result(state.get('created_ts', 0))
    incoming = flow / time.strftime('incoming-%Y%m%d-%H%M%S')
    if source.is_dir():
        incoming = source
    elif zipfile.is_zipfile(source):
        info(f'распаковываю {source} → {incoming}')
        safe_extract(source, incoming)
    else:
        blocks = parse_file_blocks(source.read_text(errors='replace'))
        if not blocks:
            raise Fail(f'{source} — не архив и в нём нет блоков «===== ФАЙЛ: путь =====»')
        incoming.mkdir(parents=True)
        for rel, text in blocks.items():
            parts = safe_rel(rel)
            if parts is None:
                info(f'  пропущен недопустимый путь: {rel}')
                continue
            (incoming.joinpath(*parts)).parent.mkdir(parents=True, exist_ok=True)
            incoming.joinpath(*parts).write_text(text)
        info(f'из {source.name} прочитано файлов: {len(blocks)}')
    names = set(tracked(base))
    cache = {}

    def base_hash(rel):
        if rel not in cache:
            cache[rel] = hashlib.sha256(show(base, rel)).hexdigest() if rel in names else None
        return cache[rel]

    decisions = classify(incoming, packet, base_hash, a.allow_outside)
    applied = [d for d in decisions if d[0] == 'apply']
    tops = Counter(d[1].split('/')[0] for d in applied if '/' in d[1])
    if applied and tops.most_common(1)[0][1] > 0.6 * len(applied) and tops.most_common(1)[0][0] not in {n.split('/')[0] for n in names}:
        info('внимание: похоже на обёртку архива, которую не удалось снять, — проверьте пути ниже')
    table([(act, rel, note) for act, rel, note, _ in decisions], ('', 'файл', 'решение'))
    worktree = Path(state['worktree'])
    for act, rel, _, path in decisions:
        if act == 'result':
            (flow / 'RESULT.md').write_bytes(path.read_bytes())
        elif act == 'apply':
            (worktree / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, worktree / rel)
    flagged = [d for d in decisions if d[0] == 'flag']
    info(f'применено {len(applied)}, на ручную проверку {len(flagged)}')
    status = run(['git', 'status', '--short'], cwd=worktree).stdout.rstrip()
    info(status or 'в ветке не появилось изменений')
    state['status'] = 'imported'
    save_state(state)


@dataclass
class Step:
    name: str
    cmd: list
    cwd: Path
    timeout: int
    env: dict | None = None
    rc: int = 0
    secs: float = 0
    out: str = ''


def python_steps(worktree, test_cmd):
    python = worktree / '.venv/bin/python'
    if not python.exists():
        python = Path(sys.executable)
    env = {'PYTHONPATH': 'src'}
    if test_cmd:
        return [Step('тесты (своя команда)', ['sh', '-c', test_cmd], worktree, 900, env)]
    steps = [Step('unittest', [python, '-m', 'unittest', 'discover', '-s', 'tests', '-v'], worktree, 900, env)]
    if run([python, '-m', 'pytest', '--version'], cwd=worktree, check=False).returncode == 0:
        steps.append(Step('pytest', [python, '-m', 'pytest', 'tests', '-q'], worktree, 900, env))
    return steps


def web_steps(worktree, build):
    steps = [] if (worktree / 'node_modules').is_dir() else [Step('npm ci', ['npm', 'ci', '--no-audit', '--no-fund'], worktree, 900)]
    steps += [Step('typegen', ['npx', 'next', 'typegen'], worktree, 300),
              Step('typecheck', ['npm', 'run', 'typecheck'], worktree, 300),
              Step('lint', ['npm', 'run', 'lint'], worktree, 300)]
    if 'test' in json.loads((worktree / 'package.json').read_text()).get('scripts', {}):
        steps.append(Step('npm test', ['npm', 'test'], worktree, 600))
    if build:
        steps.append(Step('build', ['npm', 'run', 'build'], worktree, 900))
    return steps


def cmd_verify(a):
    state = load_state(a.number)
    worktree, base = Path(state['worktree']), state['base_commit']
    if not worktree.is_dir():
        raise Fail(f'worktree не найден: {worktree}')
    flow = flow_dir(a.number)
    if (worktree / 'RESULT.md').is_file():
        shutil.copyfile(worktree / 'RESULT.md', flow / 'RESULT.md')
    statuses = status_map(worktree)
    changed = sorted(statuses)
    if not changed:
        raise Fail(f'в {worktree} нет изменений — исполнителю ещё есть что делать')
    if len(changed) > MAX_CHANGED:
        raise Fail(f'изменено {len(changed)} файлов — похоже, попали служебные файлы; разберитесь вручную')
    accepted = {rule.strip() for rule in a.accept.split(',') if rule.strip()}
    findings = dedupe([f for path, number, line in added_lines(worktree, base, statuses) for f in scan_line(path, number, line)])
    if (flow / 'RESULT.md').is_file():
        findings += scan_text('RESULT.md', (flow / 'RESULT.md').read_text(errors='replace'))
    findings = [f for f in findings if f.rule not in accepted]
    high = [f for f in findings if f.severity == 'HIGH']
    medium = [f for f in findings if f.severity == 'MEDIUM']
    stat_line = run(['git', 'diff', '--shortstat', base], cwd=worktree).stdout.strip() or 'без изменений в отслеживаемых файлах'
    new = [p for p, s in statuses.items() if s == '??']
    info(f'{worktree}  ({stat_line}; новых файлов: {len(new)})')
    for path in changed:
        info(f'  {statuses[path]:3} {path}')
    touched = [p for p in changed if p.startswith(PROTECTED_EDITS)]
    binaries = [p for p in changed if (worktree / p).is_file() and b'\0' in (worktree / p).read_bytes()[:8192]]
    for path in touched:
        info(f'  внимание: изменён защищённый путь — проверить вручную: {path}')
    for path in binaries:
        info(f'  внимание: бинарный файл: {path}')
    info(f'сканер секретов и персональных данных: HIGH {len(high)}, на проверку {len(medium)}')
    table([(f.rule, f.severity, f'{f.path}:{f.line}', f.fragment) for f in high + medium], ('правило', 'уровень', 'файл:строка', 'фрагмент'))
    is_py = lambda p: p.endswith('.py') or p == 'pyproject.toml'
    is_web = lambda p: (p.endswith(('.ts', '.tsx', '.css', '.mjs')) and not p.startswith('src/assistantd/')) or p in WEB_TRIGGERS
    steps = []
    if any(map(is_py, changed)):
        steps += python_steps(worktree, a.test_cmd)
    if any(map(is_web, changed)):
        steps += web_steps(worktree, a.build)
    if any(p.startswith('tools/agentflow/') for p in changed):
        steps.append(Step('тесты agentflow', ['python3', '-I', 'tools/agentflow/test_agentflow.py'], worktree, 300))
    with (flow / 'verify.log').open('w') as log:
        for step in steps:
            started = time.monotonic()
            done = run(step.cmd, cwd=step.cwd, check=False, timeout=step.timeout, env=dict(os.environ, **step.env) if step.env else None)
            step.rc, step.secs, step.out = done.returncode, round(time.monotonic() - started, 1), done.stdout
            log.write(f'$ {" ".join(map(str, step.cmd))}\n{step.out}\n\n')
            info(f'  [{"OK" if step.rc == 0 else "FAIL"}] {step.name} — {step.secs}s')
            if step.rc:
                info(tail(step.out, 25))
    report = dict(ok=not high and all(s.rc == 0 for s in steps),
                  tree=tree_hash(worktree, base), changed=changed, accepted=sorted(accepted),
                  high=[vars(f) for f in high], medium=[vars(f) for f in medium], stat=stat_line,
                  protected=touched, binary=binaries,
                  steps=[dict(name=s.name, cmd=[str(c) for c in s.cmd], rc=s.rc, secs=s.secs, tail=tail(s.out, 15)) for s in steps],
                  at=time.strftime('%Y-%m-%d %H:%M:%S'))
    (flow / 'verify.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    info(f'итог: {"пройдено" if report["ok"] else "НЕ пройдено"}; полный вывод — {flow / "verify.log"}')
    if not report['ok']:
        reasons = [f'{len(high)} HIGH в сканере'] * bool(high) + [f'падает шаг {s.name}' for s in steps if s.rc]
        raise Fail('проверка не пройдена: ' + ', '.join(reasons))


def scrub(text, state):
    return text.replace(state['worktree'], '.').replace(str(Path.home()), '~')


def pr_body(state, verified, result, closes):
    n = state['issue']
    lines = [f'{"Closes" if closes else "Refs"} #{n}', '', '## Отчёт исполнителя', '',
             result or '_`RESULT.md` отсутствует — описание заполняет ревьюер._', '',
             '## Изменения', '', f'{verified["stat"]}; изменено файлов: {len(verified["changed"])}', '',
             '## Проверка (`agentflow verify`)', '', '| Шаг | Команда | Результат | Время, с |', '|---|---|---|---|']
    for step in verified['steps']:
        cmd = ' '.join(step['cmd'])
        verdict = 'OK' if step['rc'] == 0 else f"FAIL ({step['rc']})"
        lines.append(f'| {step["name"]} | `{scrub(cmd if len(cmd) <= 90 else cmd[:87] + "…", state)}` | {verdict} | {step["secs"]} |')
    tests = next((s for s in verified['steps'] if s['rc']), verified['steps'][-1] if verified['steps'] else None)
    if tests:
        lines += ['', '<details><summary>Вывод тестов (последние строки)</summary>', '', '```', scrub(tests['tail'], state), '```', '', '</details>']
    lines += ['', '## Секреты и персональные данные', '',
              f'- HIGH: {len(verified["high"])}' + (f' (принято после ручной проверки: {", ".join(verified["accepted"])})' if verified['accepted'] else ''),
              f'- на проверку (MEDIUM): {len(verified["medium"])}',
              '', '## Исполнитель', '', state['executor'], '',
              '## Перед мерджем', '', '- [ ] Прочитать diff целиком',
              '- [ ] Замечания сканера и защищённые пути проверены', '- [ ] Критерии готовности из текста задачи выполнены']
    return '\n'.join(lines)


def cmd_ship(a):
    state = load_state(a.number)
    flow = flow_dir(a.number)
    worktree, base = Path(state['worktree']), state['base_commit']
    if not (flow / 'verify.json').is_file():
        raise Fail(f'сначала `verify {a.number}`')
    verified = json.loads((flow / 'verify.json').read_text())
    if not verified['ok']:
        raise Fail('последний verify не пройден — исправьте и повторите')
    if verified['tree'] != tree_hash(worktree, base):
        raise Fail('после verify появились изменения — повторите verify')
    result = (flow / 'RESULT.md').read_text(errors='replace').strip() if (flow / 'RESULT.md').is_file() else ''
    result = result[:6000] + '\n\n…(обрезано)' if len(result) > 6000 else result
    labels = set(state['labels'])
    scope = 'python' if 'python' in labels else 'web' if 'web' in labels else 'assistantd'
    commit = (f'{a.type}({scope}): #{a.number} — {state["title"]}\n\nИсполнитель: {state["executor"]}\n\n'
              f'{"Closes" if a.closes else "Refs"} #{a.number}\n')
    body = Path(a.body).expanduser().read_text() if a.body else pr_body(state, verified, result, a.closes)
    (flow / 'commit-msg.txt').write_text(commit)
    (flow / 'pr-body.md').write_text(body.rstrip() + '\n')
    if a.dry_run:
        info('--- commit ---\n' + commit + '--- PR body ---\n' + body)
        return
    run(['git', 'add', '-A'], cwd=worktree)
    if (worktree / 'RESULT.md').exists():
        run(['git', 'reset', '--quiet', '--', 'RESULT.md'], cwd=worktree)
    run(['git', 'commit', '--quiet', '--file', flow / 'commit-msg.txt'], cwd=worktree)
    run(['git', 'push', '--quiet', '-u', 'origin', state['branch']], cwd=worktree)
    pr = state.get('pr')
    if pr:
        run(['gh', 'pr', 'edit', str(pr['number']), '--body-file', flow / 'pr-body.md'], cwd=REPO)
        url = pr['url']
    else:
        label_args = [arg for label in state['labels'] for arg in ('--label', label)]
        url = run(['gh', 'pr', 'create', '--base', 'main', '--head', state['branch'], '--title', state['title'],
                   '--body-file', flow / 'pr-body.md', *label_args], cwd=REPO).stdout.strip()
        state['pr'] = dict(number=int(re.search(r'pull/(\d+)', url)[1]), url=url)
    state['pr']['state'] = 'OPEN'
    state['status'] = 'shipped'
    save_state(state)
    info(f'PR обновлён: {url}' if pr else f'PR создан: {url}')


def cmd_merge(a):
    state = load_state(a.number)
    pr = state.get('pr')
    if not pr:
        raise Fail(f'у #{a.number} нет PR — сначала `ship {a.number}`')
    worktree = Path(state['worktree'])
    if worktree.exists():
        run(['git', 'worktree', 'remove', '--force', worktree], cwd=REPO)
    run(['gh', 'pr', 'merge', str(pr['number']), '--merge', '--delete-branch'], cwd=REPO)
    if run(['git', 'branch', '--show-current'], cwd=REPO).stdout.strip() == 'main':
        run(['git', 'pull', '--ff-only', '--quiet'], cwd=REPO, check=False)
    run(['git', 'branch', '--quiet', '-D', state['branch']], cwd=REPO, check=False)
    state['pr']['state'] = 'MERGED'
    state['status'] = 'merged'
    if state.get('packet_url'):
        forget_packet(a.number)
    save_state(state)
    info(f'PR #{pr["number"]} смержен, main обновлён, worktree убран')


def cmd_clean(a):
    state = load_state(a.number)
    worktree = Path(state['worktree'])
    if worktree.exists():
        run(['git', 'worktree', 'remove', '--force', worktree], cwd=REPO)
    run(['git', 'branch', '--quiet', '-D', state['branch']], cwd=REPO, check=False)
    state['status'] = 'cleaned'
    if state.get('packet_url'):
        forget_packet(a.number)
    save_state(state)
    info(f'worktree и ветка {state["branch"]} удалены')


def cmd_status(_a):
    issues = gh_json('issue', 'list', '--label', ISSUE_LABEL, '--state', 'all', '--limit', '50', '--json', 'number,title,state')
    rows = []
    for issue in sorted(issues, key=lambda i: i['number']):
        number = issue['number']
        path = flow_dir(number) / 'state.json'
        state = json.loads(path.read_text()) if path.is_file() else {}
        pr = state.get('pr')
        if pr:
            pr['state'] = gh_json('pr', 'view', str(pr['number']), '--json', 'state')['state']
        rows.append((f'#{number}', issue['state'].capitalize(), issue['title'][:60],
                     'есть' if state and Path(state['worktree']).exists() else '—',
                     state.get('branch') or '—', f'#{pr["number"]} {pr["state"].lower()}' if pr else '—'))
    table(rows, ('задача', 'issue', 'название', 'worktree', 'ветка', 'PR'))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agentflow', description='Конвейер «задача из GitHub → исполнитель → проверка → PR».')
    commands = parser.add_subparsers(dest='command', required=True)
    pack = commands.add_parser('pack', help='собрать пакет исполнителя и worktree')
    pack.add_argument('number', type=int)
    pack.add_argument('--tasks', help='номера задач плана, например 1-4,7 (по умолчанию из заголовка задачи)')
    pack.add_argument('--spec', help='разделы спеки, например 5.2,6,8-10.4 (по умолчанию упомянутые в задаче)')
    pack.add_argument('--files', help='дополнительные файлы или каталоги через запятую')
    pack.add_argument('--executor', default='web', help='метка исполнителя для отчёта: web, opencode:<model>, subagent')
    pack.add_argument('--force', action='store_true', help='собирать, даже если задачи-предпосылки не закрыты')
    pack.add_argument('--publish', action='store_true', help='сразу опубликовать пакет в ветке packets и дать ссылку')
    pack.set_defaults(func=cmd_pack)
    import_ = commands.add_parser('import', help='принять результат исполнителя')
    import_.add_argument('number', type=int)
    import_.add_argument('path', nargs='?', help='архив или каталог результата; по умолчанию самый свежий zip из папки загрузок')
    import_.add_argument('--allow-outside', action='store_true', help='применять и изменения файлов, которых не было в пакете')
    import_.set_defaults(func=cmd_import)
    publish = commands.add_parser('publish', help='опубликовать пакет в ветке packets и дать ссылку')
    publish.add_argument('number', type=int)
    publish.add_argument('--force', action='store_true', help='опубликовать, несмотря на замечания сканера, проверенные вручную')
    publish.set_defaults(func=cmd_publish)
    verify = commands.add_parser('verify', help='проверить изменения в ветке')
    verify.add_argument('number', type=int)
    verify.add_argument('--build', action='store_true', help='дополнительно прогнать npm run build')
    verify.add_argument('--accept', default='', help='правила сканера, проверенные вручную, через запятую')
    verify.add_argument('--test-cmd', help='своя команда тестов вместо unittest discover')
    verify.set_defaults(func=cmd_verify)
    ship = commands.add_parser('ship', help='commit + push + PR')
    ship.add_argument('number', type=int)
    ship.add_argument('--closes', action='store_true', help='PR закрывает задачу (иначе только ссылка)')
    ship.add_argument('--type', default='feat', help='тип коммита: feat, fix, chore')
    ship.add_argument('--body', help='свой текст PR из файла')
    ship.add_argument('--dry-run', action='store_true', help='показать коммит и текст PR, ничего не отправляя')
    ship.set_defaults(func=cmd_ship)
    merge = commands.add_parser('merge', help='смержить PR по явной команде пользователя')
    merge.add_argument('number', type=int)
    merge.set_defaults(func=cmd_merge)
    clean = commands.add_parser('clean', help='удалить worktree и ветку задачи')
    clean.add_argument('number', type=int)
    clean.set_defaults(func=cmd_clean)
    commands.add_parser('status', help='таблица задач').set_defaults(func=cmd_status)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except Fail as error:
        sys.exit(f'ошибка: {error}')
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == '__main__':
    main()
