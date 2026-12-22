"""One reusable Git worktree, with explicit verified integration into the operator checkout."""

import hashlib
import json
from pathlib import Path
import subprocess

from state import digest, snapshot


def git(root, *args):
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError(f'workspace git {args[0]} failed: {result.stderr[-2000:]}')
    return result.stdout.strip()


def git_raw(root, *args):
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError(f'workspace git {args[0]} failed: {result.stderr[-2000:]}')
    return result.stdout


def git_optional(root, *args):
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True, timeout=60)
    return result.stdout.strip() if result.returncode == 0 else None


def clean(root):
    if git(root, 'status', '--porcelain=v1', '--untracked-files=all'):
        raise ValueError(f'workspace has uncommitted files: {root}; preserve and resolve them explicitly')


def _parse_porcelain_z(raw):
    tracked = []
    untracked = []
    parts = raw.split('\0')
    idx = 0
    while idx < len(parts):
        entry = parts[idx]
        idx += 1
        if not entry:
            continue
        status = entry[:2]
        path = entry[3:]
        if status == '??':
            untracked.append(path)
        else:
            tracked.append(path)
            if status[0] in ('R', 'C') or status[1] in ('R', 'C'):
                idx += 1
    return tracked, untracked


def _paths_collide(a, b):
    a = a.rstrip('/')
    b = b.rstrip('/')
    return a == b or a.startswith(b + '/') or b.startswith(a + '/')


def clean_for_fast_forward(root, from_head, to_head):
    raw = git_raw(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
    if not raw:
        return []
    tracked, untracked = _parse_porcelain_z(raw)
    if tracked:
        sample = ', '.join(tracked[:5])
        raise ValueError(f'workspace has uncommitted files ({sample}): {root}; preserve and resolve them explicitly')
    if not untracked:
        return []
    diff_raw = git_raw(root, 'diff', '--name-only', '-z', from_head, to_head)
    incoming = [p for p in diff_raw.split('\0') if p]
    colliding = [u for u in untracked if any(_paths_collide(u, inc) for inc in incoming)]
    if colliding:
        sample = ', '.join(colliding[:5])
        raise ValueError(
            f'workspace has uncommitted untracked files colliding with incoming changes ({sample}): '
            f'{root}; preserve and resolve them explicitly'
        )
    return untracked


def require_stopped_item(controller, *, allow_clean_discover=False):
    current = controller.store.get('current')
    if not current:
        return
    if allow_clean_discover and isinstance(current, dict) and current.get('item_id') is None and current.get('stage') == 'discover':
        return
    raise ValueError('finish or reconcile the current item before changing worktrees')


def create(controller, write_config):
    require_stopped_item(controller)
    config, store = controller.config, controller.store
    if store.get('workspace'):
        raise ValueError('this controller already has an isolated worktree')
    plan = store.get('workspace_create')
    if not plan:
        origin = config.root
        branch = git(origin, 'symbolic-ref', '--short', 'HEAD')
        identity = hashlib.sha256(str(config.home).encode()).hexdigest()[:16]
        destination = origin.parent / '.steadyloop-worktrees' / identity
        if destination.exists() or destination.is_symlink():
            raise ValueError('worktree destination already exists without an ownership receipt')
        plan = {'origin': str(origin), 'path': str(destination), 'target_branch': branch,
                'branch': 'steadyloop/' + identity, 'base': git(origin, 'rev-parse', 'HEAD')}
        with store.db:
            store.put('workspace_create', plan)
    destination = Path(plan['path'])
    if destination.is_symlink() or destination.parent.is_symlink():
        raise ValueError('worktree location cannot be a symlink')
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    if not destination.exists():
        git(plan['origin'], 'worktree', 'add', '-b', plan['branch'], str(destination), plan['base'])
    common = git(destination, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    if common != git(plan['origin'], 'rev-parse', '--path-format=absolute', '--git-common-dir') or \
            git(destination, 'symbolic-ref', '--short', 'HEAD') != plan['branch']:
        raise ValueError('existing worktree does not match the interrupted creation receipt')
    data = dict(config.data, root=str(destination))
    write_config(config.path, json.dumps(data, indent=2) + '\n')
    config.data, config.root = data, destination
    with store.db:
        store.put('workspace', plan)
        store.put('workspace_create', None)
        store.put('accepted_workspace', None)
        store.event('workspace', None, 'Isolated checkout created. Configure dependencies and checks here; no untracked data or credentials were copied.')
    return plan


def state(controller):
    plan = controller.store.get('workspace')
    if not plan:
        return {'mode': 'shared', 'path': str(controller.config.root)}
    if str(controller.config.root) != plan['path']:
        raise ValueError('configured root no longer matches its isolated worktree receipt')
    if git_optional(plan['path'], 'symbolic-ref', '--short', 'HEAD') != plan['branch']:
        raise ValueError('worker checkout changed branch; inspect before continuing')
    origin_branch = git_optional(plan['origin'], 'symbolic-ref', '--short', 'HEAD')
    origin_head = git(plan['origin'], 'rev-parse', f"refs/heads/{plan['target_branch']}")
    return {**plan, 'mode': 'isolated', 'head': controller.head(),
            'origin_branch': origin_branch, 'origin_head': origin_head,
            'verified': controller.store.get('workspace_verified')}


def sync(controller):
    info = state(controller)
    if info['mode'] != 'isolated' or info['origin_head'] == info['base']:
        return info
    require_stopped_item(controller)
    clean(info['path'])
    store = controller.store
    # If origin fast-forwarded along the worktree's own verified commits, no operator
    # changes were introduced — advance plan['base'] without invalidating verification.
    if (
        not store.get('workspace_sync')
        and git_optional(info['path'], 'merge-base', '--is-ancestor', info['origin_head'], info['head']) is not None
        and git_optional(info['path'], 'merge-base', '--is-ancestor', info['base'], info['origin_head']) is not None
    ):
        with store.db:
            plan = store.get('workspace')
            plan['base'] = info['origin_head']
            store.put('workspace', plan)
            verified = store.get('workspace_verified')
            if isinstance(verified, dict) and verified.get('base') == info['base']:
                store.put('workspace_verified', {**verified, 'base': info['origin_head']})
            store.event(
                'workspace', None,
                f"Origin fast-forwarded along verified worker history to {info['origin_head'][:10]}; base updated.",
            )
        return state(controller)
    # Invalidate first: a crash after merge must not reuse the previous review.
    pending = store.get('workspace_sync')
    previous = pending['from'] if pending else info['head']
    with store.db:
        store.put('workspace_verified', None)
        store.put('workspace_sync', {'from': previous, 'target': info['origin_head']})
    git(info['path'], 'merge', '--no-edit', info['origin_head'])
    merged = controller.head()
    finding = {'kind': 'problem', 'key': 'workspace-integration:' + merged,
        'title': 'Verify combined worker and operator changes', 'priority': 'p0', 'risk': 'low',
        'area': controller.config.scope[0],
        'evidence': f"Merged operator {info['origin_head']} into worker {previous}. Review the combined tree and all affected prior acceptance criteria.",
        'acceptance': 'Combined behavior preserves the project goal and previously verified outcomes; registered checks pass and affected contracts receive fresh review.'}
    with store.db:
        identifier, _ = store.add(finding, approved=True)
        store.db.execute('UPDATE items SET resolution_request=? WHERE id=?',
                         (json.dumps({'integration': True, 'base': info['origin_head'], 'worker_parent': previous}), identifier))
        plan = store.get('workspace')
        plan.update(base=info['origin_head'], pending_review=identifier)
        store.put('workspace', plan)
        store.put('workspace_sync', None)
        store.event('workspace', identifier, 'Combined source requires fresh checks and review before integration')
    return state(controller)


def record_verified(controller, state, receipt):
    store = controller.store
    plan = store.get('workspace')
    if not plan or plan.get('pending_review') not in {None, state['item_id']}:
        return
    store.put('workspace_verified', {**receipt, 'policy': policy_signature(controller.config), 'base': plan['base']})
    if plan.get('pending_review'):
        plan.pop('pending_review')
        store.put('workspace', plan)


POLICY_FILES = ("runner.py", "state.py", "protocol.py", "agents.py", "prompts.md", "goal.md")


def policy_signature(config):
    """Canonical verification policy hash covering only verification-relevant files and config."""
    paths = [config.home / name for name in POLICY_FILES]
    sig = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}
    sig["__policy__"] = digest(config.policy_data())
    return sig


def policy_matches(recorded, current):
    """Return True when every verification-policy entry in current matches recorded."""
    if not isinstance(recorded, dict) or not isinstance(current, dict) or not current:
        return False
    return all(recorded.get(k) == v for k, v in current.items())


def integrate(controller, expected_head):
    require_stopped_item(controller, allow_clean_discover=True)
    info = state(controller)
    if info['mode'] != 'isolated':
        raise ValueError('create an isolated worktree before integrating')
    if info['origin_branch'] != info['target_branch']:
        raise ValueError(f"operator checkout is not on {info['target_branch']}; switch back before integrating")
    intent = controller.store.get('workspace_integrate')
    recovered = bool(intent and intent['target'] == info['head'] == info['origin_head']
                     and intent['base'] == info['base'])
    if not recovered and (info['origin_head'] != expected_head or info['origin_head'] != info['base']):
        raise ValueError('operator HEAD changed; synchronize and verify the combined tree first')
    clean_for_fast_forward(info['origin'], info['base'], info['head'])
    clean(info['path'])
    receipt = info['verified']
    if not isinstance(receipt, dict) or receipt['revision'] != info['head'] or receipt['source'] != digest(snapshot(controller.config)) \
            or not policy_matches(receipt.get('policy'), policy_signature(controller.config)) or receipt['base'] != info['base'] or info.get('pending_review'):
        raise ValueError('isolated checkout has no current checks-and-review receipt; run verification first')
    if not recovered:
        with controller.store.db:
            controller.store.put('workspace_integrate', {'base':info['base'], 'target':info['head']})
        git(info['origin'], 'merge', '--ff-only', info['head'])
    if git(info['origin'], 'rev-parse', 'HEAD') != info['head']:
        raise ValueError('operator HEAD moved during integration; inspect before retrying')
    with controller.store.db:
        plan = controller.store.get('workspace')
        plan['base'] = info['head']
        controller.store.put('workspace', plan)
        controller.store.put('workspace_verified', {**receipt, 'base': info['head']})
        controller.store.put('workspace_integrate', None)
        controller.store.event('integration', None, 'Applied verified worker branch to operator checkout at ' + info['head'])
    return {'integrated': info['head'], 'origin': info['origin']}


def remove(controller, write_config, force=False):
    require_stopped_item(controller)
    config, store = controller.config, controller.store
    if store.get('workspace_integrate'):
        raise ValueError('finish the interrupted workspace integration before removing the worktree')
    info = state(controller)
    if info['mode'] != 'isolated':
        raise ValueError('no isolated worktree is configured')
    clean(info['path'])
    merged = git_optional(info['origin'], 'merge-base', '--is-ancestor', info['head'], info['origin_head']) is not None
    if not merged and not force:
        raise ValueError('isolated worktree has unintegrated commits; integrate first or pass --force to discard the worker branch')
    git(info['origin'], 'worktree', 'remove', info['path'])
    git(info['origin'], 'branch', '-D' if force and not merged else '-d', info['branch'])
    origin = Path(info['origin'])
    root_value = '..' if origin == config.home.parent else str(origin)
    data = dict(config.data, root=root_value)
    write_config(config.path, json.dumps(data, indent=2) + '\n')
    config.data, config.root = data, origin
    with store.db:
        for key in ('workspace', 'workspace_verified', 'workspace_sync', 'workspace_integrate',
                    'workspace_create', 'accepted_workspace'):
            store.put(key, None)
        store.event('workspace', None, f"Removed isolated checkout {info['path']} and returned controller to {origin}")
    return {'removed': info['path'], 'branch': info['branch'], 'origin': str(origin), 'mode': 'shared'}
