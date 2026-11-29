"""Proposed operator-only native migration. Not installed or upstream-released.

Never called by model-facing tools. Apply/recover require exact plan SHA-256 and
an exclusive maintenance window. Native locks coordinate cooperating writers;
manual writers must be excluded by the operator. No network/process operations.
"""
from __future__ import annotations
import argparse
import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from contextlib import contextmanager
from ruamel.yaml import YAML
from hermes_constants import get_hermes_home
from hermes_cli.private_mcp_lifecycle import transaction_scope, _digest
from hermes_cli.private_mcp_validation import reject_symlinks, fingerprint_artifacts, validate_server
from hermes_cli.private_mcp_skill import tree_digest, validate_skill_spec

NAME = 'mission-control'
LIMIT = 8 * 1024 * 1024


def sha(data): return hashlib.sha256(data).hexdigest()
def encode(value): return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()
def digest(value): return sha(encode(value))


def read(path):
    path = Path(path)
    reject_symlinks(path)
    s = path.stat()
    if not stat.S_ISREG(s.st_mode) or s.st_size > LIMIT:
        raise ValueError('nonregular or oversized migration input')
    return path.read_bytes()


def documents(home):
    home = Path(home).absolute()
    reject_symlinks(home)
    if not home.is_dir() or home != home.resolve() or home != Path(get_hermes_home()).resolve():
        raise ValueError('exact active profile mismatch')
    return {'config': home / 'config.yaml', 'registry': home / 'private_mcp/registry.json',
            'receipt': home / 'private_mcp/lifecycle.json', 'skill_ownership': home / 'private_mcp/skill_ownership.json'}


def source_digest():
    # Pin every module shipped by this extension, including native contracts used.
    root = Path(__file__).parent
    names = ['private_mcp_native_migration.py', 'private_mcp.py', 'private_mcp_lifecycle.py',
             'private_mcp_validation.py', 'private_mcp_skill.py', 'private_mcp_secrets.py']
    return digest({name: sha(read(root / name)) for name in names})


def package_digest(root):
    root = Path(root).absolute(); reject_symlinks(root)
    if not root.is_dir(): raise ValueError('package must be staged directory')
    files = {}
    for p in sorted(root.rglob('*')):
        reject_symlinks(p)
        if p.is_dir(): continue
        if p.suffix == '.pyc' or '__pycache__' in p.parts: continue
        if p.name.startswith('.') or p.name.endswith('.env'): raise ValueError('hidden/credential package input')
        files[p.relative_to(root).as_posix()] = sha(read(p))
        if len(files) > 512: raise ValueError('package exceeds file limit')
    if not files: raise ValueError('empty package')
    return digest(files)


def native(server):
    value = copy.deepcopy(server)
    value.pop('transport', None)
    value['type'] = 'http' if 'url' in value else 'stdio'
    value.setdefault('enabled', True)
    return value


def parse_config(data):
    parser = YAML(typ='rt'); parser.version = (1, 1); parser.preserve_quotes = True
    value = parser.load(data)
    if not isinstance(value, dict): raise ValueError('invalid config mapping')
    return value


def config_after(data, target):
    # Replace only the selected server's mapping lines; preserve all other bytes.
    cfg = parse_config(data)
    servers = cfg.get('mcp_servers')
    if not isinstance(servers, dict) or NAME not in servers: raise ValueError('missing server')
    keys = list(servers); index = keys.index(NAME)
    start = servers.lc.key(NAME)[0]
    if index + 1 < len(keys):
        end = servers.lc.key(keys[index + 1])[0]
    else:
        rootkeys = list(cfg); pos = rootkeys.index('mcp_servers')
        end = cfg.lc.key(rootkeys[pos + 1])[0] if pos + 1 < len(rootkeys) else len(data.splitlines(keepends=True))
    lines = data.splitlines(keepends=True)
    indent = servers.lc.key(NAME)[1]
    snippet = (' ' * indent + NAME + ': ' + json.dumps(target, sort_keys=True) + '\n').encode()
    output = b''.join(lines[:start]) + snippet + b''.join(lines[end:])
    expected = copy.deepcopy(cfg); expected['mcp_servers'][NAME] = target
    if parse_config(output) != expected: raise ValueError('config splice readback mismatch')
    return output


def inspect_state(home, manifest, package, *, before_data=None):
    paths = documents(home)
    before = {k: read(p) for k,p in paths.items()} if before_data is None else before_data
    cfg = parse_config(before['config'])
    reg = json.loads(before['registry']); rec = json.loads(before['receipt']); own = json.loads(before['skill_ownership'])
    home = str(Path(home).resolve())
    if reg.get('schema_version') != 1 or rec.get('schema_version') != 1 or rec.get('profile_home') != home:
        raise ValueError('registry/receipt schema or profile mismatch')
    entry = reg.get('entries', {}).get(NAME); receipt = rec.get('entries', {}).get(NAME)
    if not isinstance(entry,dict) or not isinstance(receipt,dict): raise ValueError('missing registered owner')
    if entry.get('profile_home') != home or entry.get('provenance') != 'operator-approved-custom':
        raise ValueError('registry profile/provenance mismatch')
    oldraw = bytes.fromhex(entry['manifest_hex']); old = json.loads(oldraw)
    if sha(oldraw) != entry.get('digest') or old.get('schema_version') != 1 or old.get('name') != NAME or old.get('server') != entry.get('server'):
        raise ValueError('registered manifest inconsistency')
    validate_server(old['server'])
    if entry.get('artifacts') != fingerprint_artifacts(old['server']): raise ValueError('registered executable changed')
    oldnative = native(old['server'])
    if receipt.get('state') != 'committed' or receipt.get('target') != oldnative or receipt.get('planned') != oldnative or receipt.get('owned_digest') != _digest(oldnative) or receipt.get('manifest_digest') != entry['digest']:
        raise ValueError('unapproved committed receipt drift')
    current = copy.deepcopy(oldnative)
    if 'MC_ALLOW_WRITES' in current.get('env', {}): raise ValueError('not the approved legacy drift')
    current.setdefault('env', {})['MC_ALLOW_WRITES'] = 'true'
    if cfg.get('mcp_servers', {}).get(NAME) != current: raise ValueError('unrelated native server drift')
    targetraw = read(manifest); targetmanifest = json.loads(targetraw)
    expected = copy.deepcopy(old)
    expected['server'].setdefault('env', {})['MC_ALLOW_WRITES'] = 'true'
    expected['server']['env']['MC_API_BEARER_TOKEN'] = '${MC_API_BEARER_TOKEN}'
    if targetmanifest != expected: raise ValueError('target manifest outside exact approved change')
    validate_server(targetmanifest['server'])
    spec = validate_skill_spec(old.get('companion_skill'))
    installed = Path(home) / 'skills' / spec['name']
    reject_symlinks(installed)
    if own.get('version') != 1 or own.get('profile_home') != home or own.get('skills', {}).get(spec['name']) != {'state':'owned', 'sha256':spec['sha256']}:
        raise ValueError('companion ownership drift')
    if tree_digest(installed) != spec['sha256']: raise ValueError('installed companion drift')
    pkg_hash = package_digest(package)
    target = native(targetmanifest['server'])
    afterreg = copy.deepcopy(reg)
    afterreg['entries'][NAME].update(digest=sha(targetraw), manifest_hex=targetraw.hex(), server=targetmanifest['server'], artifacts=fingerprint_artifacts(targetmanifest['server']))
    afterrec = copy.deepcopy(rec)
    afterrec['entries'][NAME].update(target=target, planned=target, owned_digest=_digest(target), manifest_digest=sha(targetraw), next_state='committed')
    after = {'registry': encode(afterreg), 'config':config_after(before['config'], target),
             'receipt':encode(afterrec), 'skill_ownership':before['skill_ownership']}
    plan = {'schema':1, 'profile':home, 'server':NAME, 'manifest':str(Path(manifest).absolute()),
            'manifest_digest':sha(targetraw), 'old_manifest_digest':entry['digest'],
            'package':str(Path(package).absolute()), 'package_digest':pkg_hash,
            'source_digest':source_digest(), 'companion':spec, 'artifacts': entry['artifacts'],
            'before_hashes':{k:sha(v) for k,v in before.items()},
            'after_hashes':{k:sha(v) for k,v in after.items()}, 'target':target}
    return plan, before, after


def make_plan(home, manifest, package):
    from hermes_cli.web_routers._common import config_write_scope
    documents(home)  # Check profile before acquiring a lock that may create dirs.
    with transaction_scope(), config_write_scope(None):
        return inspect_state(home,manifest,package)[0]


def atomic(path, data):
    path = Path(path); reject_symlinks(path)
    fd, temp = tempfile.mkstemp(prefix='.migration-', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
        if read(path) != data: raise ValueError('atomic write readback mismatch')
    finally:
        if os.path.exists(temp): os.unlink(temp)


def approved(home, planfile, approval, maintenance):
    documents(home)
    if maintenance is not True: raise ValueError('exclusive maintenance window confirmation required')
    data = read(planfile)
    if not isinstance(approval,str) or not re.fullmatch('[0-9a-f]{64}', approval) or sha(data) != approval:
        raise ValueError('exact plan approval digest mismatch')
    p = json.loads(data)
    if p.get('schema') != 1 or p.get('profile') != str(Path(home).resolve()) or p.get('server') != NAME:
        raise ValueError('plan schema/profile/server mismatch')
    if p.get('source_digest') != source_digest(): raise ValueError('migration source changed since approval')
    if sha(read(p['manifest'])) != p.get('manifest_digest') or package_digest(p['package']) != p.get('package_digest'):
        raise ValueError('approved manifest/package drift')
    manifest = json.loads(read(p['manifest']))
    if native(manifest['server']) != p['target'] or manifest.get('name') != NAME:
        raise ValueError('manifest-target binding mismatch')
    validate_server(manifest['server'])
    if fingerprint_artifacts(manifest['server']) != p['artifacts']: raise ValueError('executable drift')
    spec = validate_skill_spec(p['companion'])
    if manifest.get('companion_skill') != spec or tree_digest(Path(home) / 'skills' / spec['name']) != spec['sha256']:
        raise ValueError('companion drift')
    for key in ('before_hashes','after_hashes'):
        if set(p.get(key, {})) != set(documents(home)): raise ValueError('invalid document binding')
    return p


def journal_path(home): return Path(home) / 'private_mcp/migration-mission-control.json'


def decode_journal(home, plan, approval):
    j = json.loads(read(journal_path(home)))
    allowed = {'prepared','registry-replaced','config-replaced','receipt-replaced','committed'}
    if set(j) != {'schema','profile','approval','phase','before','after'} or j['schema'] != 1 or j['profile'] != plan['profile'] or j['approval'] != approval or j['phase'] not in allowed:
        raise ValueError('invalid journal schema/phase/approval')
    states = {}
    for state in ('before','after'):
        if set(j[state]) != set(plan[state + '_hashes']): raise ValueError('invalid journal document set')
        states[state] = {k:base64.b64decode(v, validate=True) for k,v in j[state].items()}
        if {k:sha(v) for k,v in states[state].items()} != plan[state + '_hashes']:
            raise ValueError('journal snapshots do not match approved hashes')
    # Independently derive the only allowed transition from the approved before
    # snapshots; even a newly approved inconsistent plan is not arbitrary write authority.
    derived, _, after = inspect_state(home, plan['manifest'], plan['package'], before_data=states['before'])
    if derived != plan or after != states['after']:
        raise ValueError('journal transition differs from allowlisted migration semantics')
    return j, states


def exact_state(home, states):
    now = {k:read(p) for k,p in documents(home).items()}
    order = ['registry','config','receipt']
    # Only reachable prefixes are accepted, not arbitrary before/after permutations.
    matches = []
    for n in range(4):
        expected = dict(states['before'])
        for k in order[:n]: expected[k] = states['after'][k]
        if now == expected: matches.append(n)
    if not matches: raise ValueError('foreign document edits; recovery refused')
    return max(matches), now


def advance(home, plan, approval, journal, states, fault):
    paths = documents(home)
    prefix, expected = exact_state(home, states)
    for i,k in enumerate(['registry','config','receipt']):
        if i < prefix: continue
        # Recheck artifacts and complete documents immediately before each mutation.
        if source_digest() != plan['source_digest'] or sha(read(plan['manifest'])) != plan['manifest_digest'] or package_digest(plan['package']) != plan['package_digest']:
            raise ValueError('approved source/input drift during migration')
        spec = validate_skill_spec(plan['companion'])
        if tree_digest(Path(home) / 'skills' / spec['name']) != spec['sha256']:
            raise ValueError('companion changed during migration')
        if {name:read(path) for name,path in paths.items()} != expected:
            raise ValueError('concurrent document edit; migration stopped')
        atomic(paths[k], states['after'][k]); expected[k] = states['after'][k]
        if fault: fault(k + '-replaced')
        journal['phase'] = k + '-replaced'; atomic(journal_path(home), encode(journal))
        if fault: fault(k + '-journaled')
    if {k:read(p) for k,p in paths.items()} != states['after']:
        raise ValueError('final readback mismatch')
    journal['phase'] = 'committed'; atomic(journal_path(home), encode(journal))
    if fault: fault('committed')
    return {'state':'committed','idempotent':prefix == 3}


def apply_plan(home, planfile, approval, *, maintenance=False, fault=None):
    from hermes_cli.web_routers._common import config_write_scope
    approved(home,planfile,approval,maintenance)
    with transaction_scope(), config_write_scope(None):
        p = approved(home,planfile,approval,maintenance)
        if journal_path(home).exists():
            journal, states = decode_journal(home,p,approval)
            prefix,_ = exact_state(home,states)
            if journal['phase'] != 'committed' or prefix != 3:
                raise ValueError('pending journal; explicit recover required')
            return {'state':'committed','idempotent':True}
        actual, before, after = inspect_state(home,p['manifest'],p['package'])
        if actual != p: raise ValueError('before state changed since approved plan')
        journal = {'schema':1,'profile':p['profile'],'approval':approval,'phase':'prepared',
                   'before':{k:base64.b64encode(v).decode() for k,v in before.items()},
                   'after':{k:base64.b64encode(v).decode() for k,v in after.items()}}
        atomic(journal_path(home),encode(journal))
        if fault: fault('prepared')
        return advance(home,p,approval,journal,{'before':before,'after':after},fault)


def recover_plan(home, planfile, approval, *, maintenance=False, fault=None):
    from hermes_cli.web_routers._common import config_write_scope
    approved(home,planfile,approval,maintenance)
    with transaction_scope(), config_write_scope(None):
        p = approved(home,planfile,approval,maintenance)
        journal, states = decode_journal(home,p,approval)
        return advance(home,p,approval,journal,states,fault)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['plan','apply','recover'])
    parser.add_argument('--profile', required=True)
    parser.add_argument('--manifest'); parser.add_argument('--package')
    parser.add_argument('--plan', required=True)
    parser.add_argument('--approve-plan-sha256')
    parser.add_argument('--maintenance-window-confirmed', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.action == 'plan':
            if not args.manifest or not args.package: raise ValueError('plan requires manifest and package')
            if Path(args.plan).exists(): raise ValueError('refusing to overwrite plan')
            p = make_plan(args.profile,args.manifest,args.package)
            atomic(args.plan,encode(p))
            print('Plan SHA-256:', sha(read(args.plan)))
            print('Review exact profile, source/package digests and reference-only target before approval.')
        else:
            fn = apply_plan if args.action == 'apply' else recover_plan
            print(json.dumps(fn(args.profile,args.plan,args.approve_plan_sha256,maintenance=args.maintenance_window_confirmed)))
        return 0
    except (ValueError,OSError,KeyError,TypeError) as exc:
        # Do not expose file contents or credential-bearing parser diagnostics.
        print('Migration refused:', type(exc).__name__)
        return 2


if __name__ == '__main__': raise SystemExit(main())
