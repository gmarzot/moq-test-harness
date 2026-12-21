#!/usr/bin/env python3
"""Write .testbed/inventory.json from `terraform output -json`.

    terraform output -json | lib/inventory.py --deployment D --environment E --provider P [--region R]
    lib/inventory.py ... outputs.json

The host list every command in bin/ reads (lib/hosts.sh). The v1 keys are
unchanged; schema 2 adds region, arch and per-host id and name; schema 3 adds
relays, every relay host in order, of which relay is the first. With a router
the list has it (private is its near leg, far its far leg), and each client has
far, its address behind the router. Exits 1 without writing anything when the
outputs hold no relay yet.
"""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def build(outputs, deployment, environment, provider, user='ubuntu', region=None, arch=None):
    def v(key, default=None):
        value = outputs.get(key, {}).get('value')
        return default if value is None else value

    ids = list(v('instance_ids', []))
    counter = iter(ids)

    def host(public, private, name, id_=None):
        return {'public': public, 'private': private, 'name': name, 'id': id_}

    def pairs(role, pub, priv):
        return [host(a, b, f'{role}-{i:02d}', next(counter, None))
                for i, (a, b) in enumerate(zip(v(pub, []), v(priv, [])), 1)]

    if 'relay_public_ips' in outputs:
        relays = pairs('relay', 'relay_public_ips', 'relay_private_ips')
    else:
        relays = [host(v('relay_public_ip'), v('relay_private_ip'), 'relay-01', next(counter, None))]
    first = dict(relays[0], name='relay')
    clients = pairs('client', 'client_public_ips', 'client_private_ips')
    probes = pairs('probe', 'probe_public_ips', 'probe_private_ips')
    routers = pairs('router', 'router_public_ips', 'router_private_ips')
    extra = {}
    if routers:
        extra['router'] = dict(routers[0], name='router', far=v('router_far_ips')[0])
        clients = [dict(c, far=far) for c, far in zip(clients, v('client_far_ips'))]
    return {
        'deployment': deployment, 'environment': environment, 'provider': provider, 'user': v('ssh_user', user),
        'ssh_key_file': outputs['ssh_key_file']['value'],
        'relay': first,
        'clients': clients,
        'probes': probes,
        'relays': relays,
        'schema': 3,
        'region': v('region', region),
        'arch': v('arch', arch),
        **extra,
    }


def merge(deployment, nodes, parts):
    """One host list for a deployment across regions. nodes: its nodes in order, each with its region and roles;
    parts: {region: the host list of its nodes there}."""
    first = next(iter(parts.values()))
    out = dict(first, deployment=deployment, environment=deployment, region=', '.join(parts))
    taken = {}
    for role, key in (('relay', 'relays'), ('client', 'clients'), ('probe', 'probes')):
        out[key] = []
        for n in nodes:
            roles = set(n['roles'])
            load = 'relay' not in roles and bool(roles & {'subscriber', 'publisher'})
            if not (load if role == 'client' else role in roles):
                continue
            i = taken.setdefault((key, n['region']), 0)
            taken[(key, n['region'])] += 1
            out[key].append(dict(parts[n['region']][key][i], region=n['region'], name=f'{role}-{len(out[key]) + 1:02d}'))
    out['relay'] = dict(out['relays'][0], name='relay')
    return out


def write(inv, out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + '.new')
    tmp.write_text(json.dumps(inv, indent=2) + '\n')
    os.replace(tmp, out)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('outputs', nargs='?', default='-', help='terraform output -json file (default stdin)')
    p.add_argument('--deployment', required=True)
    p.add_argument('--environment', required=True)
    p.add_argument('--provider', required=True)
    p.add_argument('--user', default='ubuntu')
    p.add_argument('--region', help='when the outputs carry none')
    p.add_argument('--arch', help='when the outputs carry none')
    p.add_argument('--out', default=str(ROOT / '.testbed' / 'inventory.json'))
    a = p.parse_args(argv)
    outputs = json.load(sys.stdin if a.outputs == '-' else open(a.outputs))
    if 'relay_public_ip' not in outputs:
        return 1
    inv = build(outputs, a.deployment, a.environment, a.provider, a.user, a.region or None, a.arch or None)
    write(inv, a.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
