"""moqx with moq-fabric: per-node config, admin API peer verbs and state.

Every listener offers drafts 16, 18 and 22, the cache is on, and the admin server
listens on the node's loopback only. Peering listens on UDP 33434; each link is
dialed by its earlier node, at the listener's address on their link network.

The fabric's moqx_api picks the moqx generation: 'peering' sets peering.method
and uses /peering routes; 'fabric' takes the fabric block alone and uses /fabric.
Its scope_id, when set, is the moq-fabric scope of moqx's service.
"""
import json

from fabric import topology
from fabric.adapter import Adapter

PEERING_PORT = 33434
ADMIN = 'http://127.0.0.1:8000'
CERT_DIR = '/etc/moqx/certs'
BINARY = '/usr/local/bin/moqx'
# A cluster-method node beside the relay, in its namespace, on ports of its own.
CLUSTER_CLIENT_PORT = 4434
CLUSTER_ADMIN_PORT = 8001
# A documentation address: validation never dials it.
TEST_HOST = '192.0.2.10'


def route(api):
    """The admin route that reports peering and prefixes the peer verbs."""
    return '/fabric' if api == 'fabric' else '/peering'


class MoqxPeering(Adapter):
    name = 'moqx-peering'
    caps = frozenset({'peer.add', 'peer.remove', 'peer.restart', 'peer.metric'})
    client_port = 4433
    client_path = '/moq-relay'
    cheap_state = True
    process = 'moqx'
    meshes = frozenset({'moq-fabric'})
    peer_port = PEERING_PORT

    def config(self, node, ctx):
        fab = ctx['fabric']
        addr = ctx['addressing']
        peers = []
        for peer in topology.dial_lists(ctx['links'], fab.order, ctx.get('dialers', ()))[node]:
            entry = {'host': topology.link_address(addr, node, peer, peer), 'port': PEERING_PORT}
            if (node, peer) in ctx.get('metrics', {}):
                entry['metric'] = ctx['metrics'][(node, peer)]
            peers.append(entry)
        return {
            'relay_id': node,
            'threads': fab.threads,
            'use_local_forwarders': True,
            'listeners': {'relay': {
                'quic_stack': 'mvfst',
                'moqt_versions': [16, 18, 22],
                'udp': {'socket': {'address': '0.0.0.0', 'port': self.client_port}},
                'tls': {'cert_file': f'{CERT_DIR}/relay.pem', 'key_file': f'{CERT_DIR}/relay.key', 'insecure': False},
                'endpoint': self.client_path,
            }},
            'services': {'default': {
                'match': [{'authority': {'any': True}, 'path': {'exact': self.client_path}},
                          {'authority': {'any': True}, 'path': {'prefix': '/'}}],
                'cache': {'enabled': True, 'max_tracks': 1000, 'max_groups_per_track': 100},
                'max_subscription_buffer_kb': 51200,
                **({} if fab.scope_id is None else {'scope_id': fab.scope_id}),
            }},
            'admin': {'address': '127.0.0.1', 'port': 8000, 'plaintext': True, 'track_metrics_enabled': True},
            **({'peering': {'method': 'fabric'}} if fab.moqx_api == 'peering' else {}),
            'fabric': {
                'node_id': node,
                'node_type': ctx['roles'].get(node, 'edge'),
                'node_metric': fab.node_metric(node),
                'listen_port': PEERING_PORT,
                'tls': {'cert_file': f'{CERT_DIR}/relay.pem', 'key_file': f'{CERT_DIR}/relay.key'},
                'peers': peers,
                'check_interval_ms': fab.check_interval_ms,
            },
        }

    def render(self, node, ctx):
        # JSON is YAML: no YAML library needed to write or test it.
        return {'config.yaml': json.dumps(self.config(node, ctx), indent=2) + '\n'}

    def service(self, node, ctx):
        return {
            'image': ctx['images'][node],
            'volumes': [f'./nodes/{node}/config.yaml:/etc/moqx/config.yaml:ro', f'./nodes/{node}/certs:{CERT_DIR}'],
            'environment': {'MOQX_JEMALLOC': 'auto'},
        }

    def poll_urls(self, node, fab=None):
        return {'peering': f'{ADMIN}{route(fab and fab.spec.moqx_api)}', 'state': f'{ADMIN}/state'}

    def ready(self, fab, node):
        r = fab.admin(node, 'GET', route(fab.spec.moqx_api))
        return r['status'] == 200

    def node_identity(self, fab, node):
        r = fab.admin(node, 'GET', route(fab.spec.moqx_api))
        return identity(json.loads(r['body'])) if r['status'] == 200 else None

    def config_cases(self, node, ctx, where):
        cfg = self.config(node, ctx)
        tls = {'cert_file': f'{where}/relay.pem', 'key_file': f'{where}/relay.key'}
        cfg['listeners']['relay']['tls'].update(tls)
        cfg['fabric']['tls'] = dict(tls)
        port = cfg['fabric']['listen_port']

        def peers(*entries):
            return lambda c: c['fabric'].update(peers=list(entries))
        # The fabric API loads its certificate as the listeners do, with no expiry check of its own.
        if ctx['fabric'].moqx_api == 'fabric':
            api = [('fabric-with-cluster-enabled', lambda c: c.update(cluster={'enabled': True}), 'fail',
                    'cluster and fabric are both set')]
        else:
            api = [
                ('fabric-method-without-block', lambda c: c.pop('fabric'), 'fail', 'fabric is required'),
                ('fabric-with-cluster-enabled', lambda c: c.update(cluster={'enabled': True}), 'fail',
                 'cluster is enabled'),
                ('cluster-method-with-fabric', lambda c: c.update(peering={'method': 'cluster'}), 'fail',
                 'peering.method is cluster'),
                ('default-method-with-fabric', lambda c: c.pop('peering'), 'fail', 'peering.method is cluster'),
                ('expired-cert', lambda c: c['fabric'].update(tls={'cert_file': f'{where}/expired.pem',
                                                                   'key_file': f'{where}/expired.key'}),
                 'fail', 'certificate is expired'),
            ]
        cases = [
            ('stock', lambda c: None, 'pass', None),
            *api,
            ('check-interval-1000', lambda c: c['fabric'].update(check_interval_ms=1000), 'fail', 'check_interval_ms'),
            ('url-peer-host', peers({'host': f'http://{TEST_HOST}/fabric', 'port': port}), 'fail', 'fabric.peers[0]'),
            ('duplicate-peer', peers({'host': TEST_HOST, 'port': port}, {'host': TEST_HOST, 'port': port}), 'fail',
             'duplicates'),
            ('localhost-own-port', peers({'host': '127.0.0.1', 'port': port}), 'fail', 'own listen port'),
            ('group-readable-key', lambda c: c['fabric']['tls'].update(key_file=f'{where}/group.key'), 'warn',
             'readable by group or others'),
        ]
        out = []
        for case, change, expect, says in cases:
            variant = json.loads(json.dumps(cfg))
            change(variant)
            out.append(dict(case=case, config=json.dumps(variant, indent=2) + '\n', expect=expect, says=says))
        return out

    def validate_argv(self, path):
        return [BINARY, 'validate-config', '--config', path]

    def other_method(self, node, ctx, where):
        cfg = self.config(node, ctx)
        for key in ('fabric', 'peering'):
            cfg.pop(key, None)
        cfg['relay_id'] = f'{node}-cluster'
        relay = cfg['listeners']['relay']
        relay['udp']['socket']['port'] = CLUSTER_CLIENT_PORT
        relay['tls'].update(cert_file=f'{where}/relay.pem', key_file=f'{where}/relay.key')
        cfg['admin']['port'] = CLUSTER_ADMIN_PORT
        return dict(method='cluster', name='cluster.yaml', config=json.dumps(cfg, indent=2) + '\n',
                    argv=[BINARY, '--config', f'{where}/cluster.yaml'], base=f'http://127.0.0.1:{CLUSTER_ADMIN_PORT}',
                    ready=route(ctx['fabric'].moqx_api), reports={'method': 'cluster'})

    def other_method_verbs(self, fab, node, peer, base):
        return [dict(verb=verb, expect=409, **self._post(fab, node, verb, peer, base=base))
                for verb in ('add-peer', 'remove-peer', 'restart-peer')]

    def peer_state(self, fab, node):
        r = fab.admin(node, 'GET', route(fab.spec.moqx_api))
        if r['status'] != 200:
            return None
        return peer_rows(json.loads(r['body']), fab.names_by_address())

    def state(self, fab, node):
        r = fab.admin(node, 'GET', '/state')
        return json.loads(r['body']) if r['status'] == 200 else None

    def namespaces(self, fab, node):
        doc = self.state(fab, node)
        return namespaces_in(doc) if doc else None

    def sample(self, doc, namespace, track):
        # Data streams on sessions whose peer subscribes; every session also holds one control stream.
        return {'streams': sum(max(0, (p.get('active_streams') or 0) - 1) for p in (doc or {}).get('peers', [])
                               if p.get('subscribe_tracks'))}

    def metrics(self, fab, node):
        r = fab.admin(node, 'GET', '/metrics')
        return r['body'] if r['status'] == 200 else None

    def _post(self, fab, node, verb, peer, metric=None, host=None, base=ADMIN):
        body = {'host': host or fab.link_address(node, peer), 'port': PEERING_PORT}
        if metric is not None:
            body['metric'] = metric
        return fab.admin(node, 'POST', f'{route(fab.spec.moqx_api)}/{verb}', body, base=base)

    def peer_add(self, fab, node, peer, metric=None, host=None):
        return self._post(fab, node, 'add-peer', peer, metric, host)

    def peer_remove(self, fab, node, peer):
        return self._post(fab, node, 'remove-peer', peer)

    def peer_restart(self, fab, node, peer):
        return self._post(fab, node, 'restart-peer', peer)

    def peer_metric(self, fab, node, peer, metric):
        return self._post(fab, node, 'set-peer-metric', peer, metric)


def peer_rows(doc, names=None):
    """Sessions from the peering status document, each named by the fabric node that holds its address."""
    names = names or {}
    rows = []
    for p in (doc or {}).get('peers', []):
        rows.append(dict(peer=names.get(p.get('host'), p.get('contact') or p.get('host')),
                         host=p.get('host'), port=p.get('port'), origin=p.get('origin'), status=p.get('status'),
                         identified=p.get('identified'), node_id=p.get('node_id'), contact=p.get('contact'),
                         node_type=p.get('node_type'), srtt_us=p.get('srtt_us'), metric=p.get('metric'),
                         node_metric=p.get('node_metric'), connect_time_us=p.get('connect_time_us'),
                         subscribe_tracks=p.get('subscribe_tracks'), publishes=p.get('publishes'),
                         active_streams=p.get('active_streams')))
    return rows


def identity(doc):
    """The node itself, from the peering status document's top level."""
    return {k: (doc or {}).get(k) for k in ('node_id', 'contact', 'node_type', 'node_metric', 'listen_port')}


def namespaces_in(doc):
    """Namespaces registered in a /state document's namespace trees (not merely cached), '/'-joined."""
    found = set()

    def walk(node):
        if not isinstance(node, dict):
            return
        ns = node.get('full_namespace')
        if ns and (node.get('publisher') or node.get('routes')):
            found.add('/'.join(map(str, ns)))
        for child in (node.get('children') or {}).values():
            walk(child)
    for svc in ((doc or {}).get('services') or {}).values():
        walk(svc.get('namespace_tree'))
    return found
