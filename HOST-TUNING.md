# Host tuning for MoQ relays and load generators

Platform settings for any relay and any load generator this harness drives. The values are the
ones the testbed applies. Each item names what applies it:

- **cloud-init**: on every OCI host at create; persists.
- **tune**: `bin/testbed-tune.sh`; rerun after every boot, resize or apply, because device
  settings revert silently.
- **manual**: not automated; set it by hand or in your deployment.

Claims follow `BENCHMARKING-GUIDE.md`: **Measured** means we saw it in our own runs (the finding,
not the figures); everything else is guidance.

Tune relay and load-generator hosts alike. **Measured:** an untuned client box carried
`RcvbufErrors` while the tuned relay beside it had none, so the loss read as the relay's.

## The reference setup

Sections 1–7 assume this setup on relays and load generators alike; §8 covers other platforms.

- **An OCI E5 or E6 Flex VM with the SR-IOV (VFIO) network type.** Not the default: set it at
  launch (a deployment's `network_type`) or in the instance's launch options, which restarts it.
  `ethtool -i <if>` then reports a VF driver such as `mlx5_core`, not `virtio_net`.
  **Measured:** paravirtualized NIC work shows up as steal and costs relay capacity; SR-IOV
  removed it.
- **Containers on the host network** (compose `network_mode: host`, Kubernetes
  `hostNetwork: true`): the host's kernel and device settings are the container's, and nothing
  NATs the relay's port.

Some settings apply only under a condition, and some exclude each other:

| setting | applies when | skip or change it when |
|---|---|---|
| RPS / RFS (§2) | fewer receive queues than CPUs: paravirtualized NICs, some large shapes | as many queues as CPUs; the dedicated CPU layout (§3) |
| `netdev_max_backlog` (§1) | RPS is on, bridge networking, loopback | otherwise unused, but harmless |
| `txqueuelen` (§2) | the `pfifo_fast` baseline | `fq_codel` and `netem` take their own `limit` |
| `mq` with `fq_codel` per queue (§2) | always | emulated delay (`DELAY_MS`) replaces it with one `netem` root |
| CPU layout (§3) | shared or dedicated, one per host | never both |
| interrupts on CPU 0 (§8) | one or two queues on a small host | a queue per CPU: keep them spread |
| NOTRACK on the relay's port (§3, §4) | host networking, nothing NATs that port | Docker `-p`, bridge networking, Kubernetes Services: raise `nf_conntrack_max` instead |
| `net.*` sysctls in a service definition (§8) | bridge networking | host networking: Docker refuses them |
| CPU governor (§3) | the guest has a cpufreq driver: bare metal | most VMs have none |
| NUMA placement (§3) | `lscpu` shows more than one node | |

## 1. Kernel, every host

Applied by cloud-init (`/etc/sysctl.d/99-quic-relay-tuning.conf`):

```
net.core.rmem_max = 67108864
net.core.wmem_max = 67108864
net.core.rmem_default = 8388608
net.core.wmem_default = 8388608
net.ipv4.udp_mem = 1048576 1572864 2097152
net.ipv4.udp_rmem_min = 262144
net.ipv4.udp_wmem_min = 262144
net.core.netdev_max_backlog = 250000
net.core.netdev_budget = 1200
net.core.netdev_budget_usecs = 12000
net.core.optmem_max = 1048576
```

- `netdev_max_backlog` bounds the per-CPU backlog that RPS, bridge (veth) networking and
  loopback pass packets through. Its default, 1000, is far too small at multi-Gbps. A
  multiqueue NIC with RPS off, on the host network, never uses it.
- `udp_mem` is in pages and caps all UDP sockets together; size it against RAM on hosts that
  hold thousands of sockets (§4).
- Some relays print recommended sysctls at startup. Where they ask for more, use theirs.
- `udp_rmem_min`, `udp_wmem_min` and `optmem_max` are per network namespace (kernel 6.8).
  Host-network containers share the host's values; a bridge network does not (§8).

Open files: `nofile 1048576`, soft and hard, for every user and root (cloud-init,
`/etc/security/limits.conf`). That file covers logins only: set the limit in the unit file and
in the container's `ulimits` (§6) too. A process inherits the limit of whatever started it, and
65536 is not enough for several thousand subscribers with several streams each.

## 2. Network device, every host

`BENCHMARKING-GUIDE.md` §6.1 has a [diagram](images/packet-path.svg) of where each of these
settings acts on the send and receive paths.

Applied by tune. All of it reverts on reboot or resize.

| setting | value | why |
|---|---|---|
| MTU | 1500, pinned by a networkd drop-in (a NetworkManager hook on Oracle Linux) | OCI's DHCP offers 9000 and AWS VPCs 9001; jumbo frames inflate results beyond what a subscriber path carries |
| combined queues | one per CPU, up to the NIC's maximum | a VF's maximum can sit below the vCPU count on large shapes |
| rings | the NIC's maximum (`ethtool -G`) | |
| qdisc | `mq`, one `fq_codel` per transmit queue | below |
| `txqueuelen` | 20000 | resets to 1000; only the `pfifo_fast` baseline uses it |
| RPS / RFS | on only with fewer receive queues than CPUs: every CPU, `rps_sock_flow_entries` 65536 | below |
| GRO, GSO | on; check `ethtool -k` | guide, Appendix A |

The qdisc:

- **`fq_codel`, not `fq`.** `fq` classifies by socket. A relay sends to every subscriber from
  one UDP socket, so under `fq` they all share one flow and its packet limit. `fq_codel` hashes
  the 5-tuple and gives each subscriber its own queue.
- **One per transmit queue under `mq`,** not one root qdisc. **Measured:** a single root makes
  every sending core contend on one lock and cut multi-sender UDP throughput.
- **Relaxed AQM:** limit 200000, flows 65536, target 20 ms, interval 200 ms, memory limit
  512 MiB, no ECN, so codel does not drop into a measurement. `QDISC=pfifo_fast` gives the
  untuned baseline for an A/B.
- **Emulated delay replaces this layout.** `DELAY_MS` installs one `netem` root, with
  `fq_codel` as its child, on every tuned host, the relay included: the single-root layout
  above. Keep delay runs apart from capacity runs, or attach `netem` under each `mq` class,
  with `fq_codel` below it.

RPS and RFS:

- With fewer receive queues than CPUs, receive work piles onto the queue cores. RPS spreads it
  over every CPU, and RFS steers each flow to the core whose thread reads it. On the reference
  setup the VF's queues spread it already, and tune leaves RPS off.
- On a large shape whose VF has fewer queues than CPUs, tune turns RPS on. Whether that helps
  there is not measured; `RPS=0` leaves it off.
- RFS works against the dedicated CPU layout (§3): it moves receive work onto the relay's
  cores.

## 3. Relay host

All manual.

- **One CPU layout per host.** Mixing them undoes both.
  - **Shared:** the relay runs on every core at the top CPU weight (cgroup `cpu.weight` 10000,
    Docker `--cpu-shares 262144`). Side services and SSH sessions get low weights
    (`systemctl set-property user.slice CPUWeight=10`), so they get only what the relay
    leaves. Queue interrupts stay spread, one queue per core. Suits small hosts, and relays
    whose busy-thread count varies.
  - **Dedicated:** the relay on a CPU set (`cpuset`, `taskset`, systemd `CPUAffinity`,
    Kubernetes' static CPU manager), counted in vCPUs: an E5 or E6 OCPU is one core with two
    hardware threads, and both threads of a core belong in the same set. The NIC's queue interrupts, RPS if on, monitoring, log
    shippers and dashboards go on the remaining cores, and RFS stays off. Suits a relay with a
    fixed number of busy threads and cores to spare. If the interrupt cores saturate (`%soft`
    in `mpstat`), use the shared layout.
- **Interrupt placement:** turn `irqbalance` off and set `/proc/irq/<n>/smp_affinity_list` from
  a boot-time unit. Interrupt names depend on the driver: a ConnectX VF (`mlx5_core`) shows
  `mlx5_comp<N>@pci:<address>`, virtio `virtio<N>-input.<M>` and `-output.<M>`. A script that
  matches one finds nothing on the other, so recheck after a resize or a network-type change.
- **No connection tracking on the relay's UDP port.** Per-packet conntrack work lands on the
  cores that carry the relay's I/O. In the raw table:

  ```sh
  iptables -t raw -I PREROUTING -p udp --dport <port> -j NOTRACK
  iptables -t raw -I OUTPUT -p udp --sport <port> -j NOTRACK
  ```

  The filter table must still accept the untracked packets. On a Docker host, edit the saved
  rules file by hand: saving the live table captures Docker's transient rules. This needs
  traffic that reaches the port directly, as on the host network. Docker's published ports,
  bridge networking and Kubernetes Services NAT through connection tracking, and NOTRACK breaks
  them (§8).
- **CPU governor and NUMA, where they exist.** Set the governor to `performance` where the
  guest has a cpufreq driver (`/sys/devices/system/cpu/cpu0/cpufreq`): bare metal does, most
  VMs do not. With more than one NUMA node (`lscpu`), keep the relay, its memory and its NIC's
  interrupts on one.
- **Allocator.** jemalloc with transparent huge pages (`MALLOC_CONF=thp:always`) helps
  allocation-heavy fan-out where the relay supports it. On glibc, a lower
  `MALLOC_MMAP_THRESHOLD_` returns large freed buffers to the OS, so RSS over a soak is honest.
- **A memory limit** (cgroup, or compose `mem_limit`), so a leak ends in a visible restart
  rather than host swap.
- **Core dumps:** no core size limit for the relay, and `kernel.core_pattern`, which is
  host-wide, pointed at a path the container mounts. Ubuntu's apport discards crashes inside
  containers.

## 4. Load-generator host

The load generator is usually the bottleneck: plan 1.5–3× the relay's client capacity, spread
over several hosts (guide §10). Everything in §1 and §2 applies, plus:

- **Thread, process and task limits** (tune), sized for about 10k subscribers per box, since
  some tools run a thread or a process per subscriber:

  ```
  kernel.threads-max = 4194304
  kernel.pid_max = 4194304
  vm.max_map_count = 4194304
  ```

  with `nproc unlimited` (`/etc/security/limits.d/`) and systemd's `DefaultTasksMax`,
  `UserTasksMax` and the user slice's `TasksMax` at `infinity`. In a container, no low
  `pids_limit` (Kubernetes: the kubelet's `podPidsLimit`).
- **One UDP socket per emulated viewer** (manual check). QUIC can carry many connections over
  one socket by connection ID, and some client stacks do. Then every viewer shares one 5-tuple,
  and each hash on the path puts them in one place: the load balancer's flow hash, the relay
  NIC's receive queue, the relay's `fq_codel` flow, and the worker thread of a relay that hashes
  source ports to threads (mvfst-based relays do). Compare the tool's socket count
  (`ss -uanp`) with its session count. Share a socket only to emulate viewers behind one NAT on
  purpose.
- **Source ports and addresses** (manual):
  - Linux picks UDP ephemeral ports unique per local address, whatever the destination, so the
    default range gives about 28k sockets per source address. Widen
    `net.ipv4.ip_local_port_range` (for example `1024 65535`) beyond that;
  - add source IPs only where something keys on the address: a load balancer that hashes on
    three or two tuples, a NIC that hashes UDP on addresses alone (`ethtool -n <if>
    rx-flow-hash udp4`; `ethtool -N <if> rx-flow-hash udp4 sdfn` adds the ports, where the
    driver allows it), or per-IP limits and DDoS rules. Several viewers per address is also
    what carrier-grade NAT looks like.
- **Connection tracking** (manual). Docker on the host loads connection tracking, so every UDP
  flow is tracked. On the host network, bypass it for the relay's port from the client side:

  ```sh
  iptables -t raw -I OUTPUT -p udp --dport <port> -j NOTRACK
  iptables -t raw -I PREROUTING -p udp --sport <port> -j NOTRACK
  ```

  A bridge-network container's traffic is NATed and must stay tracked: raise
  `net.netfilter.nf_conntrack_max` instead. `conntrack -S` and a "table full" line in `dmesg`
  show the ceiling.
- **UDP memory** (manual). Thousands of sockets share `udp_mem`; size it for the bytes they hold
  at once and watch `UDP: ... mem` in `/proc/net/sockstat` during a ramp.
- **CPU headroom.** Keep the busiest load-generator thread, not the average, below about 85% at
  any reported point (guide §14). Under the dedicated layout (§3), keep load processes off the
  interrupt cores. Watch steal: on the reference setup it stays near zero.
- **Bounded receive queues** in the tool. An unbounded per-subscriber queue turns client
  overload into memory growth and a late collapse that looks like the relay's (guide §9.3).
- **Clock** (tune on AWS, manual elsewhere): chrony against the cloud's link-local server on
  every host that stamps latency (guide §8.4).
- **Load that looks like viewers** (manual): per-viewer rate caps and a spread of delay on the
  load generator's ingress make the relay pace and queue as it does in production. Without
  them every viewer is a multi-Gbps neighbour (guide §6.1).

## 5. Cloud platform

- **Bandwidth comes with cores.** OCI's E5 and E6 Flex shapes sell 1 Gbps per OCPU; AWS "up to"
  bandwidth is a burst over a lower baseline. Check the shape's published figure (`oci compute
  shape list`, `aws ec2 describe-instance-types`) and measure the path (README, "The one rule").
- **Packets per second binds before bandwidth** on this workload. OCI publishes no PPS limits. On
  AWS the ENA driver counts the allowances it enforces: `ethtool -S <if> | grep
  allowance_exceeded` covers bandwidth, PPS, connection tracking and link-local traffic.
- **Stateless rules for the relay's port** where the cloud offers them (OCI security lists and
  network security groups), so the platform does not track every flow. A stateless rule needs
  its reverse: an ingress rule for the relay's port and an egress rule for its replies.
- **A quiet image.** Stop agents that wake on their own during a run: the OCI Cloud Agent snap,
  `irqbalance`, scheduled package updates. **Measured:** `unattended-upgrades` with
  `needrestart` restarted a relay after a library update; hold it for a test window.
- **One time daemon,** chrony against the link-local server (OCI `169.254.169.254`, AWS
  `169.254.169.123`). **Measured:** `systemd-timesyncd` and `chronyd` together fought over a
  clock and skewed cross-host timing.
- **Jumbo MTU** from DHCP: §2.

### Ubuntu or Oracle Linux 9

The harness runs on either; a deployment's `os` picks one (oci/README.md). What differs:

| | Ubuntu | Oracle Linux 9 |
|---|---|---|
| login | `ubuntu` | `opc` |
| packages | apt | dnf; Oracle's EPEL repository (node_exporter) ships disabled |
| host firewall | iptables `INPUT` rules: flush them | firewalld admits SSH only: disable it |
| MTU pin | systemd-networkd drop-in | NetworkManager dispatcher hook: the boot connection is regenerated in `/run`, so a connection MTU is lost |
| time | chrony, `/etc/chrony/chrony.conf` | chronyd, `/etc/chrony.conf`, already on the link-local server |
| tuning daemon | none | tuned with OCI profiles; their RPS/XPS and busy-polling changes apply only with attached iSCSI volumes |
| access control | AppArmor | SELinux enforcing: container bind mounts need `--security-opt label=disable` or a `:z` relabel |
| containers | Docker | Podman, with `podman-docker` for the `docker` CLI |
| runtime | newer glibc and libstdc++ | glibc 2.34, GCC 11's libstdc++: binaries built on newer distros may not load; C++20 builds use a gcc-toolset |
| kernel | GA or HWE | UEK |
| `dtrace` | absent | present: builds that probe for it (picotls) turn on USDT probes and need headers; build them with `WITH_DTRACE=OFF` |

## 6. Containers on the host network

- `network_mode: host` for the relay and the load generators (Kubernetes: `hostNetwork: true`).
  §1–§3 apply as set on the host. Docker refuses `net.*` sysctls in the service definition,
  since they would change the host's.
- In the service definition: `ulimits` (`nofile`, `core`), a CPU set or a CPU weight to match
  the layout in §3, and a memory limit.
- Bridge networking and Kubernetes Services: §8.

## 7. Verify

After every boot, resize and apply, and with every result:

```sh
./bin/testbed-tune.sh --check
ethtool -i <if>; ethtool -l <if>                         # driver (virtio_net = paravirtualized), queues
grep -E 'mlx5_comp|virtio' /proc/interrupts             # where queue interrupts land
nstat -az UdpRcvbufErrors UdpSndbufErrors UdpInErrors   # every host, before and after a run
ethtool -S <if> | grep -iE 'drop|miss|err|allowance'
tc -s qdisc show dev <if>                                # drops and overlimits
conntrack -S                                             # where conntrack is loaded
cat /proc/net/sockstat                                   # UDP sockets and memory
chronyc tracking
mpstat -P ALL 1                                          # %steal and %soft per core
```

Diff against an untouched host. A box tuned last week may not be tuned now, and one someone else
tuned may carry settings you did not expect.

Kernel acceleration for UDP and QUIC (GSO, GRO, `sendmmsg`, busy polling) is in the guide's
Appendix A.

## 8. Other platforms

What changes from the reference setup.

**Paravirtualized NICs:** OCI's default network type, Linode, most KVM hosts (virtio).

- Small shapes get one or two queues, and virtio rings often cap at 256. Receive work piles onto
  the queue cores, so tune turns RPS/RFS on, and `netdev_max_backlog` (§1) then carries every
  received packet.
- NIC work shows up as steal (see the reference setup). A capacity figure from such a host
  understates the same relay on SR-IOV.
- On a two- to four-core host, a common layout is the queue interrupts and side services on
  CPU 0, with the relay on every core at the top weight (§3, shared). It needs `RPS=0`: RPS on
  every CPU puts the receive work back on the relay's cores.

**AWS:** ENA is SR-IOV, so the reference setup applies. The differences: the allowance counters
(§5); Amazon Time Sync at `169.254.169.123` (tune sets it); MTU 9001 from DHCP; and security
groups track UDP flows unless their rules allow all traffic in both directions, with
`conntrack_allowance_exceeded` counting what that costs.

**Bare metal:** no steal and no VF limits. One queue per core up to the NIC's maximum; the
governor and NUMA items in §3 apply, and on a multi-socket host the NIC's queue interrupts stay
on its node.

**Bridge or NAT container networking:**

- The container has its own network namespace: set `udp_rmem_min`, `udp_wmem_min` and
  `optmem_max` through compose `sysctls:`, since it does not see the host's.
- Every packet goes through NAT and connection tracking, and the relay sees the bridge's
  address, not the client's. NOTRACK breaks the NAT: raise `nf_conntrack_max` instead.
- Traffic crosses a veth pair and the per-CPU backlog, so `netdev_max_backlog` applies.

**Kubernetes:**

- Relay pods on the host network, or on the cloud's native pod networking with no overlay.
- The cloud's network (L4) load balancer with `externalTrafficPolicy: Local`, which keeps the
  client's address and skips kube-proxy's extra hop (with `Cluster` the source is rewritten); on
  OCI, `oci.oraclecloud.com/load-balancer-type: "nlb"`.
- A load-balancer hash that includes ports (OCI's default `FIVE_TUPLE`) unless address affinity
  is the point.
- The load balancer's UDP flow timeout must outlast the QUIC idle timeout, or live sessions get
  rehashed.
- kube-proxy NATs Service traffic from the node port to the pod, host-network pods included, so
  NOTRACK stays off Service ports; size `nf_conntrack_max` instead.
- Node settings (§1–§3) from the node image or a privileged DaemonSet. Per-pod network sysctls
  apply only off the host network and need the kubelet's `allowedUnsafeSysctls`.
- The dedicated CPU layout (§3) through the kubelet's static CPU manager policy and integer CPU
  requests.
