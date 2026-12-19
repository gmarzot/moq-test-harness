"""The relay-neutral fabric adapter: what the harness needs from a relay to run it as a fabric.

An adapter renders each node's configuration and the relay's container, changes
peers at runtime and reads peer and route state through the fabric's control
handle (fab), which runs commands beside each relay. A verb the relay cannot
perform raises Unsupported, which a scenario reports as SKIP.
"""


class Unsupported(Exception):
    """The relay has no way to do this."""


class Adapter:
    name = ''
    # Verbs this relay performs at runtime: peer.add, peer.remove, peer.restart, peer.metric.
    caps = frozenset()
    client_port = 4433
    client_path = '/'
    # MoQT drafts its clients may use; empty means any.
    drafts = ()
    # Peer state can be read often without disturbing the fabric.
    cheap_state = False
    # The relay's process name (/proc/<pid>/comm), for CPU and memory sampling on VMs.
    process = ''
    # Mesh protocols the relay peers with, and the UDP port its peers dial.
    meshes = frozenset()
    peer_port = None

    def render(self, node, ctx):
        """{relative path: text} for one relay node under nodes/<node>/."""
        raise NotImplementedError

    def service(self, node, ctx):
        """Compose fields for the relay container: image, volumes, environment, user."""
        raise NotImplementedError

    def sidecar(self, node, ctx):
        """Compose fields for a container beside the relay that runs its control client, or None."""
        return None

    def ready(self, fab, node):
        """True once the relay answers its control interface."""
        raise NotImplementedError

    def peer_state(self, fab, node):
        """[{peer, host, origin, status, identified, node_id, contact, srtt_us, metric, subscribe_tracks, ...}]."""
        raise Unsupported(f'{self.name}: peer state')

    def node_identity(self, fab, node):
        """{node_id, contact, ...}: the node as it presents itself to its peers."""
        raise Unsupported(f'{self.name}: node identity')

    def namespaces(self, fab, node):
        """Namespaces the relay knows, as '/'-joined strings."""
        raise Unsupported(f'{self.name}: namespace state')

    def state(self, fab, node):
        """The relay's raw state document, for the record."""
        raise Unsupported(f'{self.name}: state')

    def metrics(self, fab, node):
        raise Unsupported(f'{self.name}: metrics')

    def peer_add(self, fab, node, peer, metric=None, host=None):
        """host replaces the peer's address."""
        raise Unsupported(f'{self.name}: peer.add')

    def peer_remove(self, fab, node, peer):
        raise Unsupported(f'{self.name}: peer.remove')

    def peer_restart(self, fab, node, peer):
        raise Unsupported(f'{self.name}: peer.restart')

    def peer_metric(self, fab, node, peer, metric):
        raise Unsupported(f'{self.name}: peer.metric')

    def config_cases(self, node, ctx, where):
        """[{case, config, expect, says}]: variants of the node's config for validate_argv, with certificates under
        where (relay.pem and .key, group.key readable by its group, expired.pem and .key). expect is pass, warn or
        fail; says is text the validator's output must contain, or None."""
        raise Unsupported(f'{self.name}: config validation')

    def validate_argv(self, path):
        """The command, entrypoint first, that validates the config at path in the relay's image."""
        raise Unsupported(f'{self.name}: config validation')

    def other_method(self, node, ctx, where):
        """{method, name, config, argv, base, ready, reports}: the relay started with its other peering method from
        the config file name under where, its control API's URL, a path that answers once it is up and fields its
        answer must carry."""
        raise Unsupported(f'{self.name}: another peering method')

    def other_method_verbs(self, fab, node, peer, base):
        """[{verb, expect, status, body}]: the peer verbs a relay on its other method must refuse, sent to base."""
        raise Unsupported(f'{self.name}: another peering method')

    def shared_dirs(self, node):
        """{folder under nodes/<node>/: path} mounted in both the relay and its holder."""
        return {}

    def poll_urls(self, node, fab=None):
        """{name: url} a poller beside the relay may fetch: name is peering, state or events (an event log)."""
        return {}

    def control_counters(self, doc):
        """(messages, bytes) of mesh control the relay has sent since it started, from one polled peering
        document, or None when it does not report them."""
        return None

    def sample(self, doc, namespace, track):
        """One polled peering document read for the run's track, with the keys it can tell:
        tx_bytes (cumulative bytes sent to peers), streams (data streams open on peer sessions),
        subscribed (a fabric subscribe held for the track), own_subscribe (one for local viewers)."""
        return {}


def get(name):
    if name == 'moqx-peering':
        from fabric.moqx_peering import MoqxPeering
        return MoqxPeering()
    if name == 'laps':
        from fabric.laps import Laps
        return Laps()
    if name == 'aiomoqt-relay':
        from fabric.aiomoqt_relay import AiomoqtRelay
        return AiomoqtRelay()
    raise Unsupported(f'no fabric adapter named {name!r}')
