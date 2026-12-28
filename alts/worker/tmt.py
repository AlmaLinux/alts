"""
Helpers of the tmt tests stage: tmt command line, test exclusion,
tmt context and parsing of the tmt results.

The stage itself is BaseRunner.run_tmt_tests().
"""

import fnmatch
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

__all__ = [
    'TMT_SECTION_NAME',
    'TMT_STAGE_NAME',
    'TMT_TEST_PREFIX',
    'DiscoveredTest',
    'TmtDirs',
    'TmtResult',
    'build_tmt_command',
    'build_tmt_context',
    'build_distro_context',
    'extract_step_errors',
    'TmtSkipRules',
    'exclude_from_discover',
    'find_conflicting_variants',
    'find_internal_plans',
    'get_tmt_test_key',
    'plan_discover_phases',
    'result_phase',
    'parse_os_release',
    'parse_step_status',
    'read_output_tail',
    'write_plan_discover',
]

# Result section of the single tmt tests, like 'third_party' for the
# third party tests
TMT_SECTION_NAME = 'tmt'
# The whole stage, a TESTS_MAPPING value
TMT_STAGE_NAME = 'tmt_tests'
# A single tmt test in the result and in skipped_tests (D-9)
TMT_TEST_PREFIX = 'tmt_test_'

# In "provision --how local" tmt gives the tests a PATH without /usr/sbin
TMT_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
# ... and no HOME: foomatic-rip of the cups-filters tests crashes without
# it (exit code 139 on AlmaLinux 10 and Kitten)
TMT_HOME = '/root'
# Set by ALTS for every test, "-e KEY=VALUE" of "tmt run" (tmt 1.26 and
# newer); the environment of the payload can't override them
TMT_ENVIRONMENT = {'HOME': TMT_HOME, 'PATH': TMT_PATH}
# tmt work directories like in CentOS CI: the test user can't read
# the test files in the home directory of root
TMT_WORK_DIR = '/var/tmp/tmt'
TMT_TESTS_DIR = '/var/tmp/tmt-tests'
# Where CentOS CI puts the RPMs of the build, tests look for them there
TEST_ARTIFACTS_DIR = '/var/share/test-artifacts'

# "package A from @commandline conflicts with B provided by C from ..."
DNF_CONFLICT_RE = re.compile(
    r'package (\S+) from \S+ conflicts with .+? provided by (\S+) from ',
)

# D-20: warn doesn't fail the task, it's shown separately
SUCCESS_OUTCOMES = frozenset(('pass', 'info', 'warn'))
SKIP_OUTCOMES = frozenset(('skip',))
# Everything else (fail, error, pending: the run was aborted before
# the test finished) is a failure

# Plans that need Red Hat infrastructure (ALTS-14)
INTERNAL_PLAN_MARKERS = (
    'pkgs.devel.redhat.com',
    'gitlab.cee.redhat.com',
    'gitlab.com/redhat/rhel',
)
INTERNAL_PLAN_NAME_RE = re.compile(r'(^|/)internal(/|$)')

# Context keys ALTS sets itself, ALBS can't override them
ALTS_CONTEXT_KEYS = ('distro', 'arch', 'initiator')
TMT_INITIATOR = 'albs'
TMT_ARCH_MAPPING = {
    'x86_64_v2': 'x86_64',
    'amd64': 'x86_64',
    'arm64': 'aarch64',
}


@dataclass
class TmtResult:
    name: str
    plan: str
    result: str
    note: str = ''
    duration: str = ''
    logs: List[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.result in SUCCESS_OUTCOMES

    @property
    def skipped(self) -> bool:
        return self.result in SKIP_OUTCOMES


@dataclass(frozen=True)
class TmtDirs:
    """
    Directories of one run of the tmt stage in the environment, new for
    every run: tmt reuses finished steps and their old results in an
    existing run directory. A stage run again in the same environment
    or another one beside it doesn't see those results.
    """

    token: str

    @classmethod
    def new(cls) -> 'TmtDirs':
        return cls(uuid.uuid4().hex[:12])

    @property
    def tests(self) -> str:
        """Where the copy of the tests repository goes."""
        return f'{TMT_TESTS_DIR}/{self.token}'

    @property
    def run(self) -> str:
        """--id of the tmt run that executes the tests."""
        return f'{TMT_WORK_DIR}/{self.token}/run'

    @property
    def discover(self) -> str:
        """--id of the discovery of the tests the skip rules leave out."""
        return f'{TMT_WORK_DIR}/{self.token}/discover'


@dataclass(frozen=True)
class DiscoveredTest:
    """A test of discover/tests.yaml of a plan."""

    # As in the results: /<phase>/<name> in a plan with several discover
    # phases, <name> in a plan with one
    name: str
    # discover phase of the test
    phase: str = ''


def get_tmt_test_key(name: str) -> str:
    """Name of a tmt test in the result and in skipped_tests."""
    return f'{TMT_TEST_PREFIX}{name}'


def _glob_tokens(pattern: str) -> Tuple[str, ...]:
    """
    An fnmatch pattern split into '*', '?', [...] sets and characters,
    as fnmatch reads it: '[' without a closing ']' is a character.
    """
    tokens = []
    i = 0
    while i < len(pattern):
        if pattern[i] == '[':
            j = i + 1
            if j < len(pattern) and pattern[j] == '!':
                j += 1
            if j < len(pattern) and pattern[j] == ']':
                j += 1
            j = pattern.find(']', j)
            if j != -1:
                tokens.append(pattern[i:j + 1])
                i = j + 1
                continue
        tokens.append(pattern[i])
        i += 1
    return tuple(tokens)


def _token_regex(token: str) -> str:
    """
    Regex of a token of _glob_tokens(). Only what the re module of
    Python 3.6 knows: tmt 1.26 of EPEL 8 runs there.
    """
    if token == '*':
        return '.*'
    if token == '?':
        return '.'
    if len(token) > 1:
        body = token[1:-1]
        negate = body.startswith('!')
        if negate:
            body = body[1:]
        body = re.sub(r'([\\&~|\[])', r'\\\1', body)
        if not negate and body.startswith('^'):
            body = '\\' + body
        return f'[{"^" if negate else ""}{body}]'
    return re.escape(token)


def _glob_regex(tokens: Iterable[str]) -> str:
    return ''.join(_token_regex(token) for token in tokens)


def _strip_glob_prefix(tokens: Tuple[str, ...], prefix: str) -> Set[Tuple[str, ...]]:
    """
    Patterns of the rest of a name: the pattern matches prefix + rest
    if and only if one of them matches rest.
    """
    states = {tokens}
    for char in prefix:
        states = {rest for state in states for rest in _glob_step(state, char)}
    return states


def _glob_step(tokens: Tuple[str, ...], char: str) -> Set[Tuple[str, ...]]:
    if not tokens:
        return set()
    head, rest = tokens[0], tokens[1:]
    if head == '*':
        # '*' takes the character and stays, or matches nothing
        return {tokens} | _glob_step(rest, char)
    if head == char or head == '?' or (
        len(head) > 1 and re.fullmatch(_token_regex(head), char)
    ):
        return {rest}
    return set()


class TmtSkipRules:
    """
    The tmt_test_<pattern> rules of skipped_tests (D-9): fnmatch
    patterns of the test names of the results, /<phase>/<name> in a
    plan with several discover phases. In such a plan a rule may give
    the name without the phase prefix too, then it applies in every
    phase.
    """

    def __init__(self, skipped_tests: Iterable[str]):
        self.patterns = sorted({
            rule[len(TMT_TEST_PREFIX):]
            for rule in skipped_tests
            if rule.startswith(TMT_TEST_PREFIX) and len(rule) > len(TMT_TEST_PREFIX)
        })
        self._tokens = [_glob_tokens(pattern) for pattern in self.patterns]
        # One regex for all the rules: fnmatch compiles a pattern per call
        # and keeps only the last 256 or so
        self._regex = (
            re.compile(f'(?s:{"|".join(_glob_regex(t) for t in self._tokens)})\\Z')
            if self.patterns else None
        )

    def __bool__(self) -> bool:
        return bool(self.patterns)

    def match(self, name: str, phase: Optional[str] = None) -> bool:
        """
        Whether a rule matches the test name of the results; phase: the
        discover phase of the test if its plan has several, the name
        without the /<phase> prefix is matched too.
        """
        if self._regex is None:
            return False
        if self._regex.match(name):
            return True
        prefix = f'/{phase}/'
        return bool(phase) and name.startswith(prefix) and bool(
            self._regex.match(name[len(prefix) - 1:])
        )

    def exclude_regex(self, phase: str, several_phases: bool) -> Optional[str]:
        """
        "exclude" of an fmf discover phase for the rules: tmt matches it
        with re.search() against the name of a test in the phase, which
        has no phase prefix yet. A rule with the prefix of the phase
        gives the patterns of the rest of the name, a rule with the
        prefix of another phase gives none.
        """
        patterns = set(self._tokens)
        if several_phases:
            for tokens in self._tokens:
                patterns |= _strip_glob_prefix(tokens, f'/{phase}')
        if not patterns:
            return None
        return f'^(?:{"|".join(sorted(_glob_regex(t) for t in patterns))})$'


def parse_os_release(text: str) -> Dict[str, str]:
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        result[key.strip()] = value.strip().strip('"\'')
    return result


def build_distro_context(os_release: Dict[str, str], dist_version: str) -> str:
    """
    Value of the tmt "distro" context (D-8, D-22, ALTS-14):
    almalinux-9.7,centos-stream-9,rhel-9.7 for AlmaLinux 9.7 and
    almalinux-kitten-10,centos-stream-10 for Kitten, which is ahead of
    RHEL 10.x and has no RHEL minor version.
    """
    version_id = os_release.get('VERSION_ID') or str(dist_version)
    major = version_id.split('.')[0]
    names = ' '.join((
        str(dist_version),
        os_release.get('NAME', ''),
        os_release.get('VERSION', ''),
    )).lower()
    if 'kitten' in names:
        return f'almalinux-kitten-{major},centos-stream-{major}'
    return f'almalinux-{version_id},centos-stream-{major},rhel-{version_id}'


def build_tmt_context(
    os_release: Dict[str, str],
    dist_version: str,
    dist_arch: str,
    extra_context: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """
    tmt context: distro, arch and initiator set by ALTS, then the context
    from ALBS (component and the context of alts.yaml).

    Returns the context and the keys of ALBS that were ignored because
    ALTS sets them itself.
    """
    context = {
        'distro': build_distro_context(os_release, dist_version),
        'arch': TMT_ARCH_MAPPING.get(dist_arch, dist_arch),
        'initiator': TMT_INITIATOR,
    }
    ignored = []
    for key, value in (extra_context or {}).items():
        if key in ALTS_CONTEXT_KEYS:
            ignored.append(key)
            continue
        if isinstance(value, (list, tuple)):
            value = ','.join(str(item) for item in value)
        context[key] = str(value)
    return context, ignored


def plan_name_regex(plan: str) -> str:
    return f'^{re.escape(plan)}$'


def build_tmt_command(
    plans: List[str],
    context: Dict[str, str],
    environment: Optional[Dict[str, str]] = None,
    test_filter: Optional[str] = None,
    feeling_safe: bool = True,
    *,
    run_dir: str,
    timeout: Optional[int] = None,
    discover_only: bool = False,
) -> List[str]:
    """
    tmt [--feeling-safe] -c ... run --id DIR -e HOME=/root -e PATH=... --all
        provision --how local plans --name ^PLAN$ ... [tests --filter FILTER]

    --feeling-safe: tmt >= 1.77 refuses "provision --how local" without
    it, tmt 1.26 from EPEL 8 doesn't know it (ALTS-6).
    """
    cmd = []
    if timeout:
        cmd.extend(['timeout', '--kill-after=60', str(timeout)])
    cmd.append('tmt')
    if feeling_safe:
        cmd.append('--feeling-safe')
    for key, value in context.items():
        cmd.extend(['-c', f'{key}={value}'])
    cmd.extend(['run', '--id', run_dir])
    for key, value in (environment or {}).items():
        if key in TMT_ENVIRONMENT:
            continue
        cmd.extend(['-e', f'{key}={value}'])
    for key, value in TMT_ENVIRONMENT.items():
        cmd.extend(['-e', f'{key}={value}'])
    if discover_only:
        cmd.append('discover')
    else:
        cmd.extend(['--all', 'provision', '--how', 'local'])
    cmd.append('plans')
    for plan in plans:
        cmd.extend(['--name', plan_name_regex(plan)])
    if test_filter:
        cmd.extend(['tests', '--filter', test_filter])
    return cmd


def _iter_strings(data: Any) -> Iterable[str]:
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _iter_strings(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            yield from _iter_strings(value)


def find_conflicting_variants(
    dnf_output: str,
    packages: Iterable[str],
) -> Dict[str, str]:
    """
    Packages of a build that dnf can't install because of another package
    of the same build, by name: {variant: package it conflicts with}.

    Such a pair is a package and its variant, brltty and brltty-minimal,
    coreutils and coreutils-single: the variant has the name of the
    package with a suffix. Other pairs are not in the result, there is
    no telling which of the two the tests are for.

    packages are the names of all packages of the build.
    """
    names = set(packages)
    variants = {}
    for match in DNF_CONFLICT_RE.finditer(dnf_output):
        first, second = sorted(
            (nevra.rsplit('-', 2)[0] for nevra in match.groups()), key=len,
        )
        if {first, second} <= names and second.startswith(f'{first}-'):
            variants[second] = first
    return variants


def find_internal_plans(
    plans: List[str],
    exported_plans: Optional[List[dict]] = None,
) -> Dict[str, str]:
    """
    Plans that need Red Hat infrastructure and are not run (ALTS-14):
    named .../internal or discovering/importing tests from internal
    Red Hat repositories. Returns {plan: reason}.

    exported_plans is the output of "tmt plans export".
    """
    exported = {
        plan.get('name'): plan
        for plan in (exported_plans or [])
        if isinstance(plan, dict)
    }
    result = {}
    for plan in plans:
        if INTERNAL_PLAN_NAME_RE.search(plan):
            result[plan] = 'internal plan'
            continue
        data = exported.get(plan)
        if not data:
            continue
        sources = [data.get('discover'), data.get('plan')]
        for value in _iter_strings(sources):
            marker = next(
                (marker for marker in INTERNAL_PLAN_MARKERS if marker in value),
                None,
            )
            if marker:
                result[plan] = f'uses internal Red Hat repository {value}'
                break
    return result


class _Plain(str):
    """
    A plain (unquoted) scalar of YAML as it is written. PyYAML reads YAML
    1.1, fmf and tmt read YAML 1.2: "yes", "on", "0755", "1:30" or
    "1_000" are true, 493, 90 and 1000 for one, strings or other numbers
    for the other.
    """


class _VerbatimLoader(yaml.SafeLoader):
    """
    Reads every plain scalar as _Plain, the text written: nothing is
    converted, so it can be written back as it was and compared as text.
    """

    yaml_implicit_resolvers: dict = {}

    def construct_verbatim_str(self, node):
        value = self.construct_scalar(node)
        return _Plain(value) if node.style is None else value


_VerbatimLoader.add_constructor('tag:yaml.org,2002:str', _VerbatimLoader.construct_verbatim_str)

# Strings that read as strings as plain scalars of YAML 1.1 and 1.2
_PLAIN_SAFE_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_+-]*')
_PLAIN_KEYWORDS = frozenset((
    'y', 'n', 'yes', 'no', 'on', 'off', 'true', 'false', 'null',
))


class _VerbatimDumper(yaml.SafeDumper):
    """
    Writes a _Plain back as the plain scalar it was and quotes any other
    string unless both YAML 1.1 and 1.2 read it as a string.
    """

    yaml_implicit_resolvers: dict = {}

    def represent_plain(self, data):
        return self.represent_scalar('tag:yaml.org,2002:str', str(data))

    def represent_text(self, data):
        plain = _PLAIN_SAFE_RE.fullmatch(data) and data.lower() not in _PLAIN_KEYWORDS
        return self.represent_scalar('tag:yaml.org,2002:str', data, style=None if plain else "'")


_VerbatimDumper.add_representer(_Plain, _VerbatimDumper.represent_plain)
_VerbatimDumper.add_representer(str, _VerbatimDumper.represent_text)

# discover and the keys of fmf that change it: discover+, discover-,
# discover+<, discover~ ...
_DISCOVER_KEY_RE = re.compile(r'discover[+\-<~]*')


def write_plan_discover(text: str, discover: List[dict]) -> str:
    """
    The text of <plan>/main.fmf with the discover phases (read by
    parse_exported_plans(verbatim=True)) in place of the discover keys
    it has and "discover+: []": the other keys of the file stay as they
    are written, line by line. A file with only comments or nothing in
    it is an empty node for fmf.

    Raises ValueError if the file isn't a block mapping at the top
    level.
    """
    lines = text.splitlines(keepends=True)
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    # "---" alone: an empty document
    if isinstance(node, yaml.ScalarNode) and node.tag == 'tag:yaml.org,2002:null' and not node.value:
        node = None
    if node is not None:
        if not isinstance(node, yaml.MappingNode) or node.flow_style or any(
            key.start_mark.column for key, _ in node.value
        ):
            raise ValueError('it is not a block mapping')
        starts = [key.start_mark.line for key, _ in node.value] + [len(lines)]
        dropped = set()
        for index, (key, _) in enumerate(node.value):
            if isinstance(key, yaml.ScalarNode) and _DISCOVER_KEY_RE.fullmatch(key.value):
                dropped.update(range(starts[index], starts[index + 1]))
        lines = [line for number, line in enumerate(lines) if number not in dropped]
    kept = ''.join(lines)
    if kept and not kept.endswith('\n'):
        kept += '\n'
    return kept + yaml.dump(
        {'discover': discover, 'discover+': []},
        Dumper=_VerbatimDumper,
        sort_keys=False,
        allow_unicode=True,
        width=1 << 30,
    )


def _load_yaml_list(text: str, loader=yaml.SafeLoader) -> List[dict]:
    data = yaml.load(text, Loader=loader) if text else None
    if not data:
        return []
    if isinstance(data, dict):
        data = [data]
    return [item for item in data if isinstance(item, dict)]


def parse_exported_plans(text: str, verbatim: bool = False) -> List[dict]:
    """
    The plans of "tmt plans export". verbatim: every plain scalar is
    the text tmt has written (_Plain), not the value PyYAML reads.
    """
    return _load_yaml_list(text, _VerbatimLoader if verbatim else yaml.SafeLoader)


def read_discovered_tests(text: str) -> List[dict]:
    data = yaml.safe_load(text)
    if not isinstance(data, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get('name'), str)
        or not (item.get('discover-phase') or item.get('discover_phase'))
        for item in data
    ):
        raise ValueError('Invalid tmt discover/tests.yaml')
    return data


def parse_discovered_tests(text: str) -> List[DiscoveredTest]:
    return [
        DiscoveredTest(
            entry['name'], entry.get('discover-phase') or entry['discover_phase'],
        )
        for entry in read_discovered_tests(text)
    ]


def plan_discover_phases(exported_plan: dict) -> List[dict]:
    """
    The discover phases of a plan of "tmt plans export", each with its
    name: tmt names an unnamed phase default-<index>.
    """
    discover = exported_plan.get('discover') or []
    if isinstance(discover, dict):
        discover = [discover]
    return [
        dict(phase, name=phase.get('name') or f'default-{index}')
        for index, phase in enumerate(discover)
        if isinstance(phase, dict)
    ]


def result_phase(name: str, phase_names: List[str]) -> Optional[str]:
    """
    The discover phase of a test of the results by its /<phase>/ prefix,
    None in a plan with a single phase: tmt adds no prefix there.
    """
    if len(phase_names) < 2:
        return None
    return next(
        (phase for phase in phase_names if name.startswith(f'/{phase}/')),
        None,
    )


def exclude_from_discover(phases: List[dict], rules: TmtSkipRules) -> List[dict]:
    """
    The discover phases of a plan without the tests the rules match:
    an fmf phase gets an exclude regex, a shell phase loses the tests.
    tmt applies them in the run that executes the tests, to what that
    run discovers, phase by phase.
    """
    several = len(phases) > 1
    result = []
    for phase in phases:
        phase = dict(phase)
        name = phase['name']
        if phase.get('how') == 'fmf':
            regex = rules.exclude_regex(name, several)
            if regex:
                excludes = phase.get('exclude') or []
                if isinstance(excludes, str):
                    excludes = [excludes]
                phase['exclude'] = [*excludes, regex]
        elif phase.get('how') == 'shell' and isinstance(phase.get('tests'), list):
            phase['tests'] = [
                test for test in phase['tests']
                if not (
                    isinstance(test, dict)
                    and isinstance(test.get('name'), str)
                    and rules.match(
                        f'/{name}{test["name"]}' if several else test['name'],
                        name if several else None,
                    )
                )
            ]
        result.append(phase)
    return result


def read_plan_results(text: str, plan: str) -> List[TmtResult]:
    data = yaml.safe_load(text)
    if not isinstance(data, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get('name'), str)
        or not item['name']
        or not isinstance(item.get('result'), str)
        or item['result'] not in SUCCESS_OUTCOMES | SKIP_OUTCOMES | {'error', 'fail', 'pending'}
        for item in data
    ):
        raise ValueError('Invalid tmt execute/results.yaml')
    results = []
    for item in data:
        logs = item.get('log') or []
        if isinstance(logs, str):
            logs = [logs]
        results.append(
            TmtResult(
                name=item['name'],
                plan=plan,
                result=item['result'],
                note=_note_to_text(item.get('note')),
                duration=str(item.get('duration') or ''),
                logs=[str(log) for log in logs],
            )
        )
    return results


def tmt_exit_matches_results(exit_code: int, results: List[TmtResult]) -> bool:
    outcomes = {result.result for result in results}
    if not outcomes:
        return exit_code in (0, 3)
    if 'error' in outcomes:
        return exit_code == 2
    if outcomes & {'fail', 'warn'}:
        return exit_code == 1
    if outcomes == {'skip'}:
        return exit_code in (2, 4)
    # tmt 1.26 exits 2 when the only outcomes are info and/or skip.
    return exit_code == 0 or (exit_code == 2 and 'pass' not in outcomes)


def _note_to_text(note: Any) -> str:
    if not note:
        return ''
    if isinstance(note, (list, tuple)):
        return '; '.join(str(item) for item in note)
    return str(note)


def get_output_log(result: TmtResult) -> Optional[str]:
    for log in result.logs:
        if Path(log).name == 'output.txt':
            return log
    return result.logs[0] if result.logs else None


def read_output_tail(text: str, lines: int = 20, limit: int = 2000) -> str:
    tail = '\n'.join(text.rstrip('\n').splitlines()[-lines:])
    if len(tail) > limit:
        tail = tail[-limit:]
    return tail


def make_result_keys(results: List[TmtResult]) -> List[str]:
    """
    Result keys: tmt_test_<name>; a test that is in more than one of the
    selected plans gets the plan appended: tmt_test_<name>@<plan>.
    """
    plans_by_name: Dict[str, set] = {}
    for result in results:
        plans_by_name.setdefault(result.name, set()).add(result.plan)
    keys = []
    for result in results:
        key = get_tmt_test_key(result.name)
        if len(plans_by_name[result.name]) > 1:
            key = f'{key}@{result.plan}'
        keys.append(key)
    return keys


def format_result_summary(result: TmtResult, output_tail: str = '') -> str:
    lines = [
        f'Result: {result.result}',
        f'Plan: {result.plan}',
    ]
    if result.duration:
        lines.append(f'Duration: {result.duration}')
    if result.note:
        lines.append(f'Note: {result.note}')
    if output_tail:
        lines.extend(['', output_tail])
    return '\n'.join(lines)


def count_outcomes(results: Iterable[TmtResult]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for result in results:
        counts[result.result] = counts.get(result.result, 0) + 1
    return counts


def parse_step_status(text: str) -> Optional[str]:
    """
    Status of a step of a plan from its <step>/step.yaml: "done" once
    the step has finished, "todo" while it runs or after it has failed
    (tmt 1.26 and 1.78 alike).
    """
    data = yaml.safe_load(text) if text else None
    if not isinstance(data, dict):
        return None
    status = data.get('status')
    return str(status) if status else None


ANSI_ESCAPE_REGEX = re.compile(r'\x1b\[[0-9;]*m')


def plan_had_no_tests(output: str, plan: str) -> bool:
    in_plan = False
    for line in ANSI_ESCAPE_REGEX.sub('', output).splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            in_plan = line.strip() == plan
        if in_plan and line.strip().endswith('No tests found, finishing plan.'):
            return True
    return False


def extract_step_errors(
    output: str,
    plan: str,
    step: str = 'discover',
    limit: int = 10,
) -> List[str]:
    """
    Errors of a failed step of a plan in the tmt output: the "fail:"
    lines of the step (tmt 1.78) and the causes tmt prints at the end
    of the run, which stops at the failed plan (the only place tmt 1.26
    has the error in):

    /plans/tier1/public
        discover
            how: fmf
            fail: Command 'git clone https://...' returned 128.
        report
    plan failed.
    The exception was caused by 1 earlier exceptions
    Cause number 1:
        Command 'git clone https://...' returned 128.
        stderr (3/3 lines)
        ~~~~~~~~
        fatal: Authentication failed for 'https://...'

    The first line of a cause and the "fatal:" lines of git in it are
    taken; "warn:" lines (fmf schema warnings, ...) are not errors.
    """
    errors: List[str] = []

    def add(error: str):
        if error and error not in errors:
            errors.append(error)

    lines = ANSI_ESCAPE_REGEX.sub('', output).splitlines()
    in_plan = in_step = False
    step_indent = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_plan = stripped == plan
            in_step = False
            continue
        if not in_plan:
            continue
        if stripped == step:
            in_step, step_indent = True, indent
            continue
        if in_step and indent <= step_indent:
            in_step = False
        if in_step and stripped.startswith(('fail:', 'Error:')):
            add(stripped)
    fail_texts = {error.split(':', 1)[1].strip() for error in errors}
    in_causes = cause_first_line = False
    for line in lines:
        stripped = line.strip()
        if re.fullmatch(r'Cause number \d+:', stripped):
            in_causes = cause_first_line = True
            continue
        if not stripped or not in_causes:
            continue
        if cause_first_line:
            cause_first_line = False
            if (
                stripped not in fail_texts
                and not stripped.startswith('The exception was caused')
            ):
                add(stripped)
            continue
        if stripped.startswith('fatal:'):
            add(stripped)
    return errors[:limit]
