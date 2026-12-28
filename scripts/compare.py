"""Compare already-fetched branches with HEAD. No pulls, checkout, code execution or pushes."""
import argparse
import json
import os
import re
import subprocess


def git(*args):
    return subprocess.check_output(['git', '--no-replace-objects', *args], text=True,
                                   env=dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_OPTIONAL_LOCKS='0'),
                                   timeout=30).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('remote', help='trusted local remote name, e.g. upstream or peer')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', args.remote):
        parser.error('use a simple remote name')
    if git('rev-parse', '--is-shallow-repository') != 'false':
        parser.error('use a full clone for comparisons')
    base = git('rev-parse', '--verify', 'HEAD^{commit}')
    prefix = 'refs/remotes/' + args.remote + '/'
    refs = git('for-each-ref', '--sort=refname', '--format=%(objectname) %(refname) %(symref)', prefix)
    rows = []
    for line in refs.splitlines():
        fields = line.split()
        if len(fields) != 2:  # symbolic HEAD alias
            continue
        tip, ref = fields
        if not ref.startswith(prefix):
            continue
        ahead, incoming = git('rev-list', '--left-right', '--count', base + '...' + tip).split()
        rows.append(dict(branch=ref[len(prefix):], tip=tip, local_only=int(ahead), incoming=int(incoming)))
    if not rows:
        parser.error('no fetched branches; verify remote and fetch first')
    print(json.dumps(dict(base=base, remote=args.remote, branches=rows), indent=2, ensure_ascii=True))


if __name__ == '__main__':
    main()
