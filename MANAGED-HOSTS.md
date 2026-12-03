# Managed hosts and private deployment configuration

The harness can share test definitions across cloud-created and externally
managed hosts. Host creation, management access and certificate issuance can be
owned by a separate deployment project. Keep its identities and procedures out
of this repository, including when this repository has a private mirror.

## What is already reusable

| Capability | Existing interface | Boundary |
|---|---|---|
| Separate deployments, suites and plans | `MOQBENCH_CONFIG` search path | Store organization-specific files outside the harness. |
| Existing machines | `provider = "static"`; `lib/hosts.sh` inventory or host environment variables | Static lifecycle skips VM creation/destruction, not provisioning or relay restarts. |
| Distribution and NIC choice | OCI `os`, image variables, `network_type` | Image identifiers and metadata belong in private deployment configuration. |
| Relay and load-tool containers | Image settings and `lib/container.sh` | Host networking avoids a container bridge; it does not verify the VM's NIC, cloud routes or firewall. |
| Performance measurement | Suites, video shapes, telemetry and reports | Run outputs contain host details and remain local. |

The stock OCI module creates its own network and uses cloud-init for host setup.
It does not currently adopt an organization's existing subnets, managed image
bootstrap, reserved endpoint or certificate service as a single deployment flavor.
Use external infrastructure for those resources until explicit adapters exist.

## Managed-image constraints

Do not run the stock cloud-init or setup path unchanged on managed images:
`oci/cloud-init.yaml.tftpl` changes host firewalls, provisioning installs packages,
and `testbed-tune.sh` changes NIC settings and system-wide limits. A managed image
may already own those settings. Keep its management/security agents and required
access path intact; apply only the settings agreed for that environment.

`testbed-tune.sh --check` reports current settings without applying them, provided
the host supports the harness's noninteractive SSH command execution. Bastion or
logged interactive-shell access is not automatically interchangeable with that
interface. Keep organization-specific access wrappers private.

`moqbench run --no-setup` skips setup, but measured runs can still stop and restart
relays and load tools. It is **not** an attach-only mode for a persistent service.
A future externally managed relay adapter must explicitly separate ownership of
start/stop, port/configuration, certificates and result collection.

The current container launcher uses `docker` (which may be a Podman-compatible
command), host networking, broad host-directory mounts and container label
separation disabled. That is not a claim of compatibility with every managed-host
policy. A confined deployment may require a separate launcher with scoped,
SELinux-labelled mounts. Do not disable host SELinux to make it work.

## Container capacity

`lib/container.sh` sets these limits for both relays and load tools:

```bash
CONTAINER_PIDS_LIMIT=16384
CONTAINER_SHM_SIZE=512m
```

Override them in the shell or ignored `.env`. They are ceilings, not reserved
resources. Runtime defaults can otherwise exhaust the task budget in a
thread-heavy subscriber workload. Cgroup PID limits count threads as well as
processes. Host/service ancestor limits can still be lower than the container
setting, and host socket buffer limits still govern host-network containers.
These options cover this launcher, not the separate fabric/contribution runners.

Record the runtime, image digest, effective task/file limits, shared-memory size,
network namespace, socket limits and NIC driver alongside each result. A short
successful traffic test is a prerequisite to a scaling run, not a capacity result.

## Keeping mirrors interchangeable

Treat every branch intended for either harness mirror as public-compatible.
Share generic code, synthetic examples and public relay adapters. Keep private
relay wrappers, image classes, network identities, access wrappers, DNS/PKI
configuration, raw logs, state, plans and credentials in a separately controlled
project or ignored local directories. Ignore rules alone do not stop forced adds.

Before committing, check exactly the staged blobs, not just working files:

```bash
python3 bin/check-public-tree.py
python3 bin/check-public-tree.py --deny-file ~/private-deploy/publication-deny.txt
```

The optional local file holds literal private names, domains, addresses or other
identifiers, one per line. Never add it to the shared repository. Findings print
paths and rule names without leaking matching values. The built-in checks catch
concrete cloud identifiers, common token/private-key formats and local-only paths;
they cannot identify every secret or organization-specific reference.

Before pushing, inspect the commits and check each new tree (a clean final tree
cannot remove private content from earlier commits):

```bash
git log --oneline upstream/main..HEAD
git diff --stat upstream/main...HEAD
for commit in $(git rev-list upstream/main..HEAD); do
  python3 bin/check-public-tree.py --ref "$commit" \
    --deny-file ~/private-deploy/publication-deny.txt || break
done
```

These checks do not inspect commit messages or binary payloads semantically.
Review messages and diffs too. Share selected reviewed branches through PRs;
avoid blanket mirroring of private backup or deployment branches.

## Short video suite for an existing relay

Prepare platform-independent aiomoqt `load_sim` scenarios and an acceptance manifest:

```bash
python3 bin/video-scale-suite.py prepare --output .testbed/short-video \
  --rates 2 4 10 --aggregates 3600 7200 --clients 2 --duration 65
```

Rates are Mbps per synthetic track; aggregates are requested payload Mbps across
all clients. The example exercises two populations per rate. Each scenario's
subscriber count is **per client**; `suite.json` records the total. Run exactly
one publisher and one subscriber role on each client, using the same scenario,
namespace and scheduled start epoch. The scenario uses 30 objects/s, two-second
groups, one track per session, a roughly 15-second join, and a short steady hold.
It does not generate encoded video or prove a codec/resolution's quality.

Execute through your existing approved management adapter. The preparation and
report commands do not SSH, provision, tune or restart anything. A private
adapter may import `lib/video_scale.py` to share the exact preparation/assessment
logic while retaining its own transport and lifecycle policy.

For a persistent relay, the adapter should:

1. Verify the running image/version, health, effective network/runtime limits,
   synchronized clocks and absence of another load run.
2. Pass a small payload test with trusted TLS before fanout. Record protocol draft,
   congestion control, URL, image digest and any private-address hostname mapping.
3. Start only uniquely named load containers with host networking and explicit
   PID/FD limits, a duration watchdog and a shared start epoch. Record whether the
   publisher is colocated with the relay or on another host.
4. Collect `report.csv`, `output.log`, `finished.json` (`runner_exit`), scenario,
   connection metadata and separate relay/load-generator telemetry from every host.
   Retain failure artifacts. Stop only the load jobs the adapter created.
5. Evaluate delivery, population and latency together, including incomplete runs:

```bash
python3 bin/video-scale-suite.py report \
  --suite .testbed/short-video/suite.json --case video-2mbps-1800 \
  --client results/run/client1 --client results/run/client2
```

The report sums client throughput/counts and uses the worst reported client/shard
p90 and p99; it does not invent a pooled percentile. It requires five aligned
steady samples, the full population, at least 95% of requested payload and tails
within 500 ms, plus successful tool exits. Any missing report fails acceptance.
These fixed tests do not automatically back off on latency. Keep each test short;
choose aggregate targets below the measured path ceiling before interpreting
relay capacity. Keep actual results and deployment identities out of commits.

DNS, certificate registration/approval, secret delivery and service renewal belong
to the deployment owner. The portable contract is a resolvable hostname, a matching
trusted certificate and key, restricted file permissions, atomic activation with
rollback, expiry monitoring, and payload verification after activation. Internal
orchestration, issuance services, IAM identities and approval procedures remain in
an organization-controlled deployment repository, not this mirrorable harness.
