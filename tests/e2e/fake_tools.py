"""
Fake docker, terraform, ansible-playbook and git for the flow tests of
a whole ALTS task (tests/e2e). The tests put wrappers named after the
tools first in PATH, so ALTS runs its real code and only the external
tools are fake:

- terraform apply reads the docker.tf ALTS rendered and "creates" the
  container: its settings go to <state>/containers/<name>/config.json,
  its file system is <state>/containers/<name>/fs;
- docker exec emulates the commands ALTS runs in the container, tmt
  included: the fake tmt takes the tests of a plan from the scenario
  results (real tmt results.yaml files), selects them with the plan and
  test regexes of its command line and the discover phases of
  <plan>/main.fmf in the tree the way tmt does, and writes results.yaml
  and output.txt like tmt;
- every call is appended to <state>/calls.jsonl.

Environment: FAKE_ALTS_STATE (state directory), FAKE_ALTS_SCENARIO
(scenario directory, see tests/fixtures/tmt/README.md).

usage: fake_tools.py docker|terraform|ansible-playbook|git ARGS...
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path

import yaml

STATE = Path(os.environ['FAKE_ALTS_STATE'])
SCENARIO = Path(os.environ['FAKE_ALTS_SCENARIO'])

OS_RELEASES = {
    '8': 'NAME="AlmaLinux"\nVERSION="8.10 (Cerulean Leopard)"\n'
         'ID="almalinux"\nVERSION_ID="8.10"\n',
    '9': 'NAME="AlmaLinux"\nVERSION="9.9 (Chartreuse Bobcat)"\n'
         'ID="almalinux"\nVERSION_ID="9.9"\n',
    '10-kitten': 'NAME="AlmaLinux Kitten"\nVERSION="10 (Lion Cub)"\n'
                 'ID="almalinux"\nVERSION_ID="10"\n',
}
# tmt 1.26 in EPEL 8 has no --feeling-safe, tmt >= 1.77 requires it
# for "provision --how local"
TMT_HELP_OLD = 'Usage: tmt [OPTIONS] COMMAND [ARGS]...\n  --root PATH\n'
TMT_HELP_NEW = TMT_HELP_OLD + '  --feeling-safe  Allow unsafe actions.\n'


def log_call(tool, args, **extra):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / 'calls.jsonl', 'a') as fd:
        fd.write(json.dumps({'tool': tool, 'args': args, **extra}) + '\n')


def scenario():
    return yaml.safe_load((SCENARIO / 'scenario.yaml').read_text())


def container_dir(name):
    return STATE / 'containers' / name


def container_config(name):
    path = container_dir(name) / 'config.json'
    if not path.exists():
        return None
    return json.loads(path.read_text())


def save_config(name, config):
    (container_dir(name) / 'config.json').write_text(json.dumps(config))


# The images of the worker: the platforms of a tag it has locally (the
# containerd image store keeps several). A tag the scenario doesn't know
# has only linux/amd64, as on a worker that has run x86_64 tasks
HOST_PLATFORM = 'linux/amd64'


def local_images():
    path = STATE / 'images.json'
    return json.loads(path.read_text()) if path.exists() else {}


def image_platforms(image):
    return local_images().get(image, [HOST_PLATFORM])


def image_id(image, platform):
    return 'sha256:' + hashlib.sha256(f'{image} {platform}'.encode()).hexdigest()


def add_image_platform(image, platform):
    images = local_images()
    platforms = images.setdefault(image, [HOST_PLATFORM])
    if platform not in platforms:
        platforms.append(platform)
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / 'images.json').write_text(json.dumps(images))


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def in_fs(name, path):
    return container_dir(name) / 'fs' / path.lstrip('/')


def out(stdout='', stderr='', code=0):
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)
    sys.exit(code)


# terraform

def parse_docker_tf(text):
    container = text[text.index('resource "docker_container"'): ]

    def value(block, key):
        match = re.search(rf'^\s*{key}\s*=\s*(.+)$', block, re.M)
        return match.group(1).strip() if match else None

    tmpfs = re.search(r'tmpfs = \{(.*?)\}', container, re.S)
    sysctls = re.search(r'sysctls = \{(.*?)\}', container, re.DOTALL)
    command = value(container, 'command')
    security_opts = value(container, 'security_opts')
    return {
        'name': json.loads(value(container, 'name')),
        'image': value(container, 'image'),
        'platform': json.loads(value(container, 'platform') or 'null'),
        'cgroupns_mode': json.loads(value(container, 'cgroupns_mode') or 'null'),
        'security_opts': json.loads(security_opts) if security_opts else [],
        'tmpfs': re.findall(r'"([^"]+)" = ""', tmpfs.group(1)) if tmpfs else [],
        'sysctls': dict(
            re.findall(r'"([^"]+)" = "([^"]*)"', sysctls.group(1))
        ) if sysctls else {},
        'command': json.loads(command) if command else None,
        'privileged': value(container, 'privileged') == 'true',
        'running': True,
    }


def terraform(args):
    log_call('terraform', args, cwd=os.getcwd())
    command = args[0]
    if command == 'init':
        out('Terraform has been successfully initialized!\n')
    tf = Path('docker.tf').read_text()
    name = parse_docker_tf(tf)['name']
    if command == 'apply':
        config = parse_docker_tf(tf)
        assert config['image'] == 'var.image_id'
        tfvars = Path('docker.auto.tfvars').read_text()
        resolved = json.loads(tfvars.split('=', 1)[1].strip())
        platform = config['platform']
        image = next(
            image for image, platforms in local_images().items()
            if platform in platforms and image_id(image, platform) == resolved
        )
        config['image'] = image
        config['image_id'] = resolved
        config['image_platform'] = platform
        config['runtime_platform'] = platform or HOST_PLATFORM
        version = image.rsplit(':', 1)[1]
        major = '10-kitten' if 'kitten' in version else version.split('.')[0]
        config['init'] = '-init' in image
        config['tmt_help'] = TMT_HELP_OLD if major == '8' else TMT_HELP_NEW
        fs = container_dir(name) / 'fs'
        fs.mkdir(parents=True)
        save_config(name, config)
        (fs / 'etc').mkdir()
        (fs / 'etc' / 'os-release').write_text(OS_RELEASES[major])
        out('Apply complete! Resources: 2 added, 0 changed, 0 destroyed.\n')
    if command == 'output':
        out(name)
    if command == 'destroy':
        config = container_config(name)
        if config:
            config['destroyed'] = True
            save_config(name, config)
        out('Destroy complete! Resources: 2 destroyed.\n')
    out(stderr=f'unknown terraform command {args}', code=1)


# ansible-playbook

def ansible_playbook(args):
    variables = args[args.index('-e') + 1] if '-e' in args else ''
    tags = args[args.index('-t') + 1] if '-t' in args else ''
    log_call('ansible-playbook', args, tags=tags, variables=variables)
    out('PLAY RECAP\nlocalhost: ok=10 changed=5 failed=0\n')


# git

def git(args):
    log_call('git', args, cwd=os.getcwd())
    commit = scenario()['commit']
    if args[0] in ('init', 'remote'):
        out()
    if args[0] == 'fetch':
        if '--depth' in args and args[-1] != commit:
            out(stderr=f"fatal: couldn't find remote ref {args[-1]}\n",
                code=128)
        out()
    if args[0] == 'checkout':
        if args[-1] != commit:
            out(stderr=f"error: pathspec '{args[-1]}' did not match\n",
                code=1)
        Path('.fmf').mkdir(exist_ok=True)
        Path('.fmf', 'version').write_text('1\n')
        Path('HEAD.sha').write_text(commit)
        out()
    if args[:2] == ['rev-parse', 'HEAD']:
        out(Path('HEAD.sha').read_text() + '\n')
    out(stderr=f'unknown git command {args}', code=1)


# docker

def docker(args):
    log_call('docker', args)
    command = args[0]
    if command == 'version':
        out('29.10.0\n')
    if args[:2] == ['image', 'inspect']:
        platform, image = option(args, '--platform'), args[-1]
        if platform not in image_platforms(image):
            out(stderr=(
                f'Error response from daemon: image with reference {image} '
                f'was found but does not provide the specified platform '
                f'({platform})\n'
            ), code=1)
        add_image_platform(image, platform)
        os_name, arch, *variant = platform.split('/')
        info = {'Id': image_id(image, platform), 'Os': os_name, 'Architecture': arch}
        if variant:
            info['Variant'] = variant[0]
        out(json.dumps(info) + '\n')
    if args[:2] == ['image', 'ls']:
        # the classic store lists every platform image it has
        out(''.join(
            image_id(image, platform) + '\n'
            for image, platforms in local_images().items()
            for platform in platforms
        ))
    if command == 'pull':
        image = args[-1]
        add_image_platform(image, option(args, '--platform'))
        out(f'docker.io/{image}\n')
    if command == 'inspect':
        config = container_config(args[-1])
        if not config or config.get('destroyed'):
            out(stderr=f'Error: No such object: {args[-1]}\n', code=1)
        out('true\n' if config['running'] else 'false\n')
    if command == 'cp':
        src, dst = args[1], args[2]
        if ':' in src:
            name, path = src.split(':', 1)
            src_path, dst_path = in_fs(name, path), Path(dst)
        else:
            name, path = dst.split(':', 1)
            src_path, dst_path = Path(src), in_fs(name, path)
        if not src_path.exists():
            out(stderr=f'Error: No such file or directory: {src}\n', code=1)
        if dst == '-':
            with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as archive:
                archive.add(src_path, arcname='.')
            out()
        if ':' in src and (STATE / 'read_only_backup').exists():
            out(stderr='symlinkat backup-http_ca/directory-hash/002c0b4f.0: permission denied', code=1)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if dst_path.is_dir():
            # docker cp puts the source into an existing directory
            dst_path = dst_path / src_path.name
        if src_path.is_dir():
            shutil.copytree(src_path, dst_path)
        else:
            shutil.copyfile(src_path, dst_path)
        out()
    if command == 'rm':
        out(args[-1] + '\n')
    if command == 'exec':
        docker_exec(args[1:])
    out(stderr=f'unknown docker command {args}', code=1)


def docker_exec(args):
    options = {}
    while args[0].startswith('-'):
        options.setdefault(args[0], []).append(args[1])
        args = args[2:]
    name, cmd = args[0], args[1:]
    config = container_config(name)
    if not config or config.get('destroyed'):
        out(stderr=f'Error: No such container: {name}\n', code=1)
    if not config['running']:
        out(stderr=f'Error: container {name} is not running\n', code=1)
    if cmd[0] == 'timeout':
        cmd = cmd[3:]
    if cmd[0] == 'cat':
        path = in_fs(name, cmd[1])
        if not path.is_file():
            out(stderr=f'cat: {cmd[1]}: No such file or directory\n', code=1)
        out(path.read_text())
    if cmd[:2] == ['mkdir', '-p']:
        in_fs(name, cmd[2]).mkdir(parents=True, exist_ok=True)
        out()
    if cmd[0] == 'dnf' and cmd[1] == 'download':
        destdir = in_fs(name, cmd[cmd.index('--destdir') + 1])
        destdir.mkdir(parents=True, exist_ok=True)
        for spec in cmd[cmd.index('--destdir') + 2:]:
            (destdir / f'{spec}.rpm').write_text('rpm')
        out()
    if cmd[0] == 'bash' and 'rpm -qp' in cmd[2]:
        artifacts = in_fs(name, '/var/share/test-artifacts')
        out(''.join(f'{p.name[:-4]} {"a" * 64}\n' for p in artifacts.glob('*.rpm')))
    if cmd[0] == 'bash' and 'install' in cmd[2]:
        artifacts = in_fs(name, '/var/share/test-artifacts')
        installed = sorted(p.name[:-4] for p in artifacts.glob('*.rpm'))
        config['installed'] = installed
        save_config(name, config)
        out('Complete!\n')
    if cmd[:2] == ['rpm', '-qa'] and '--qf' in cmd:
        out(''.join(f'{spec} {"a" * 64}\n' for spec in config.get('installed', [])))
    if cmd[:2] == ['rm', '-f']:
        in_fs(name, cmd[2]).unlink(missing_ok=True)
        out()
    if cmd[0] == 'tmt':
        tmt(name, config, cmd[1:], options.get('--workdir', [''])[0])
    # lsblk, df, rpm -qa, py.test... in the regular stages
    out()


# tmt

def plan_results_dir(plan):
    return SCENARIO / 'results' / plan.lstrip('/') / 'execute'


def plan_tests(plan):
    path = plan_results_dir(plan) / 'results.yaml'
    if not path.exists():
        return None
    # Tests a real run didn't report because ALTS left them out of it
    extra = scenario().get('extra_tests', {}).get(plan, [])
    return (yaml.safe_load(path.read_text()) or []) + extra


def plan_phases(plan):
    """Discover phases of a plan, scenario 'phases' (default-0 if none)."""
    return scenario().get('phases', {}).get(plan) or ['default-0']


def split_phase(plan, test_name):
    """
    Discover phase of a test and the name "tmt run tests --name" sees.
    With several discover phases tmt names a test /<phase>/<name> in
    discover and in the results, but applies "tests --name" inside the
    phase, to the name without the prefix.
    """
    phases = plan_phases(plan)
    if len(phases) > 1:
        for phase in phases:
            if test_name.startswith(f'/{phase}/'):
                return phase, test_name[len(phase) + 1:]
        raise AssertionError(f'{test_name} has no phase of {plan}')
    return phases[0], test_name


PLAN_FILES = {}


def plan_override(name, workdir, plan):
    """
    <plan>/main.fmf of the tree tmt runs in: the data of the plan node
    there override what the other files of the tree give it (fmf reads
    the deepest directory of a node last). None if there is none.
    """
    path = in_fs(name, workdir) / plan.lstrip('/') / 'main.fmf'
    if path not in PLAN_FILES:
        PLAN_FILES[path] = yaml.safe_load(path.read_text()) if path.is_file() else None
    return PLAN_FILES[path]


def discover_phases(discover):
    phases = discover if isinstance(discover, list) else [discover]
    return [
        dict(phase, name=phase.get('name') or f'default-{i}')
        for i, phase in enumerate(phases or [])
    ]


def exported_plan(name, workdir, plan):
    """
    "tmt plans export" of a plan: the scenario plans_export, the discover
    of <plan>/main.fmf if the tree has one. adjust_discover: {<plan>:
    <phase>} of the scenario is an adjust rule of the plan that adds a
    phase under the context of the run: tmt applies it to the data of the
    tree, the export of the scenario has it already.
    """
    override = plan_override(name, workdir, plan['name'])
    if override is None:
        return plan
    discover = discover_phases(override['discover'])
    extra = scenario().get('adjust_discover', {}).get(plan['name'])
    if extra:
        discover.append(extra)
    return dict(plan, discover=discover)


def excluded_by_tree(name, workdir, plan, test_name):
    """
    The test is left out by its discover phase in <plan>/main.fmf: fmf
    phases drop the tests their exclude regexes find in the name without
    the phase prefix, shell phases run the tests they list.
    """
    override = plan_override(name, workdir, plan)
    if override is None:
        return False
    phase_name, test = split_phase(plan, test_name)
    for phase in discover_phases(override['discover']):
        if phase['name'] != phase_name:
            continue
        if phase.get('how') == 'shell':
            return test not in [item['name'] for item in phase.get('tests') or []]
        return any(re.search(regex, test) for regex in phase.get('exclude') or [])
    raise AssertionError(f'{plan} has no phase {phase_name} in {workdir}')


def tmt(name, config, args, workdir):
    if args == ['--help']:
        out(config['tmt_help'])
    if args[0] == '--feeling-safe' and '--feeling-safe' not in config['tmt_help']:
        out(stderr='Error: No such option: --feeling-safe\n', code=2)
    feeling_safe = args[0] == '--feeling-safe'
    if feeling_safe:
        args = args[1:]
    context = {}
    while args[0] == '-c':
        key, value = args[1].split('=', 1)
        context[key] = value
        args = args[2:]
    if args[:2] == ['plans', 'export']:
        exported = [
            exported_plan(name, workdir, plan)
            for plan in scenario().get('plans_export', [])
            if any(re.search(regex, plan['name']) for regex in args[4:])
        ]
        out(yaml.safe_dump(exported))
    assert args[0] == 'run', args
    run_id = args[args.index('--id') + 1]
    environment = [
        args[i + 1] for i, arg in enumerate(args) if arg == '-e'
    ]
    plan_regexes, test_regexes, test_filters = [], [], []
    section = None
    i = args.index('--id') + 2
    while i < len(args):
        arg = args[i]
        if arg in ('plans', 'tests'):
            section = arg
        elif arg == '--name':
            (plan_regexes if section == 'plans' else test_regexes).append(
                args[i + 1],
            )
            i += 1
        elif arg == '--filter':
            test_filters.append(args[i + 1])
            i += 1
        i += 1
    discover_only = 'discover' in args and '--all' not in args
    if not discover_only and not feeling_safe and (
        '--feeling-safe' in config['tmt_help']
    ):
        out(stderr='Error: provision --how local requires --feeling-safe\n',
            code=2)
    plans = [
        plan for plan in scenario()['plans']
        if any(re.search(regex, plan) for regex in plan_regexes)
    ]
    executed = {}
    outcomes = []
    errors = []
    discover_fail = scenario().get('discover_fail', {})
    for plan in plans:
        if not config['running']:
            # tmt was killed with the container, later plans don't run
            break
        if plan in discover_fail:
            # tmt saves discover/step.yaml as "todo" when it wakes the
            # step up and "done" only once discover has finished; a
            # failed discover leaves "todo" and an empty results.yaml
            plan_dir = in_fs(name, run_id) / plan.lstrip('/')
            write_step_status(plan_dir, 'todo')
            (plan_dir / 'execute').mkdir(parents=True, exist_ok=True)
            (plan_dir / 'execute' / 'results.yaml').write_text('[]\n')
            errors.append(
                f'{plan}\n    discover\n        how: fmf\n'
                f'        fail: {discover_fail[plan]}\n'
                '    report\n        summary: no results found\n'
            )
            executed[plan] = []
            # tmt stops there, later plans don't run (tmt 1.78)
            break
        plan_dir = in_fs(name, run_id) / plan.lstrip('/')
        state = plan_dir / 'discover' / 'tests.yaml'
        step = plan_dir / 'discover' / 'step.yaml'
        if step.is_file() and yaml.safe_load(step.read_text())['status'] == 'done':
            # The run directory has the plan done already: tmt repeats
            # no step of it, neither discover nor execute, and reports
            # the old results again
            executed[plan] = []
            old = plan_dir / 'execute' / 'results.yaml'
            if old.is_file() and not discover_only:
                outcomes.extend(
                    result['result']
                    for result in yaml.safe_load(old.read_text()) or []
                )
            continue
        # late_tests: {<plan>: [<test>]} of the scenario are tests the
        # first discovery of the plan in the container doesn't see yet,
        # like a test committed to the repository of a phase after it
        late = scenario().get('late_tests', {}).get(plan, [])
        first = plan not in config.setdefault('discovered', [])
        config['discovered'].append(plan)
        save_config(name, config)
        tests = [
            test for test in plan_tests(plan)
            if all(
                re.search(regex, split_phase(plan, test['name'])[1])
                for regex in test_regexes
            )
            and not excluded_by_tree(name, workdir, plan, test['name'])
            and not (first and test['name'] in late)
        ]
        phase_key = (
            'discover-phase' if '--feeling-safe' in config['tmt_help']
            else 'discover_phase'
        )
        write_step_status(plan_dir, 'done')
        state.write_text(yaml.safe_dump([
            {'name': test['name'], 'path': test['name'],
             phase_key: split_phase(plan, test['name'])[0]}
            for test in tests
        ]))
        if discover_only:
            continue
        if tests:
            for step in ('provision', 'prepare', 'execute', 'report', 'finish'):
                write_step_status(plan_dir, 'done', step)
        executed[plan] = [test['name'] for test in tests]
        if tests:
            outcomes.extend(
                result['result']
                for result in write_results(name, config, plan_dir, tests, plan)
            )
            if not config['running']:
                write_step_status(plan_dir, 'todo', 'execute')
    log_call(
        'tmt', args, workdir=workdir, run_id=run_id, context=context,
        environment=environment, feeling_safe=feeling_safe,
        plan_regexes=plan_regexes, test_regexes=test_regexes,
        test_filters=test_filters, discover_only=discover_only,
        executed=executed,
    )
    if not config['running']:
        out('Aborted!\n', code=143)
    if errors:
        # tmt exits with 2 on an error, as for a test with the error
        # outcome
        out(f'summary: {len(outcomes)} tests executed\n',
            '\n'.join(errors) + '\nplan failed.\n', code=2)
    if discover_only:
        out()
    no_tests = ''.join(f'{plan}\n    warning: No tests found, finishing plan.\n'
                       for plan, tests in executed.items() if not tests)
    code = 3 if not outcomes else 0
    if set(outcomes) & {'fail', 'warn'}:
        code = 1
    if 'error' in outcomes:
        code = 2
    out(f'{no_tests}summary: {len(outcomes)} tests executed\n', code=code)


def write_step_status(plan_dir, status, name='discover'):
    """discover/step.yaml of a plan, as tmt saves it."""
    step = plan_dir / name / 'step.yaml'
    step.parent.mkdir(parents=True, exist_ok=True)
    step.write_text(yaml.safe_dump({'status': status, 'data': []}))


def write_results(name, config, plan_dir, tests, plan):
    """Writes execute/results.yaml and output.txt logs of a plan.

    A log the scenario has (a real output.txt of the test) is copied,
    the others are made up.
    """
    execute = plan_dir / 'execute'
    execute.mkdir(parents=True, exist_ok=True)
    reboot = scenario().get('reboot')
    results = []
    for test in tests:
        result = dict(test)
        if not config['running']:
            # tmt was killed with the container: unfinished tests stay
            result.update({'result': 'pending', 'log': []})
            results.append(result)
            continue
        for log in result.get('log') or []:
            log_path = execute / log
            log_path.parent.mkdir(parents=True, exist_ok=True)
            real_log = plan_results_dir(plan) / log
            if real_log.is_file():
                shutil.copyfile(real_log, log_path)
                continue
            log_path.write_text(
                f':: [   LOG    ] :: {test["name"]}\n'
                f':: [  {test["result"].upper():^6}  ] :: RESULT: '
                f'{test["name"]}\n'
            )
        results.append(result)
        if test['name'] == reboot:
            config['running'] = False
            save_config(name, config)
    if (STATE / 'read_only_backup').exists():
        backup = execute / 'data' / 'backup-http_ca' / 'directory-hash'
        backup.mkdir(parents=True, exist_ok=True)
        (backup / '002c0b4f.0').symlink_to('GlobalSign_Root_R46.pem')
        backup.chmod(0o555)
    (execute / 'results.yaml').write_text(yaml.safe_dump(results))
    return results


TOOLS = {
    'docker': docker,
    'terraform': terraform,
    'ansible-playbook': ansible_playbook,
    'git': git,
}

if __name__ == '__main__':
    TOOLS[sys.argv[1]](sys.argv[2:])
