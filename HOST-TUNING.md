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

- `netdev_max_backlog` defaults to 1000, far too small at multi-Gbps.
- `udp_mem` is in pages and caps all UDP sockets together; size it against RAM on hosts that
  hold thousands of sockets (§4).
- Some relays print recommended sysctls at startup. Where they ask for more, use theirs.
- `udp_rmem_min`, `udp_wmem_min` and `optmem_max` are per network namespace (kernel 6.8): a
  container on a bridge network does not see the host's values (§6).

Open files: `nofile 1048576`, soft and hard, for every user and root (cloud-init,
`/etc/security/limits.conf`). Set it in the unit file or service definition too: a process
inherits the limit of whatever started it, and 65536 is not enough for several thousand
subscribers with several streams each.

## 2. Network device, every host

Applied by tune. All of it reverts on reboot or resize.

| setting | value | why |
|---|---|---|
| MTU | 1500, pinned by a networkd drop-in | OCI's DHCP offers 9000 and AWS VPCs 9001; jumbo frames inflate results beyond what a subscriber path carries |
| combined queues | one per CPU, up to the NIC's maximum | small virtual NICs grant one or two |
| rings | the NIC's maximum (`ethtool -G`) | virtio often caps at 256 |
| `txqueuelen` | 20000 | resets to 1000 |
| qdisc | `mq`, one `fq_codel` per transmit queue | below |
| RPS / RFS | every CPU, `rps_sock_flow_entries` 65536, when there are fewer receive queues than CPUs | moves subscribers' ACK traffic off the one or two queue cores |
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

## 3. Relay host

All manual.

- **No connection tracking on the relay's UDP port.** Per-packet conntrack work lands on the
  cores that carry the relay's I/O. In the raw table:

  ```sh
  iptables -t raw -I PREROUTING -p udp --dport <port> -j NOTRACK
  iptables -t raw -I OUTPUT -p udp --sport <port> -j NOTRACK
  ```

  The filter table must still accept the untracked packets. On a Docker host, edit the saved
  rules file by hand: saving the live table captures Docker's transient rules.
- **Interrupts away from the relay's busiest threads.** Turn `irqbalance` off and pin the NIC's
  queue interrupts (`/proc/irq/<n>/smp_affinity_list`) from a boot-time unit. On a small host,
  put interrupts and side services on CPU 0 and the relay on the rest. On a multi-threaded relay
  with a queue per core, give each queue its own core and match the relay's I/O threads to them.
  Recheck after a resize.
- **A CPU set for the relay** (`cpuset`, `taskset`, systemd `CPUAffinity`). Keep monitoring,
  log shippers and dashboards off those cores. On a host too small to give up a core, let the
  relay use every core at the top CPU weight (cgroup `cpu.weight` 10000, Docker `--cpu-shares
  262144`) and give side services and SSH sessions low weights (`systemctl set-property
  user.slice CPUWeight=10`), so they get only what the relay leaves.
- **CPU governor `performance`.** On multi-socket hosts keep the relay, its memory and its NIC's
  interrupts on one NUMA node.
- **Allocator.** jemalloc with transparent huge pages (`MALLOC_CONF=thp:always`) helps
  allocation-heavy fan-out where the relay supports it. On glibc, a lower
  `MALLOC_MMAP_THRESHOLD_` returns large freed buffers to the OS, so RSS over a soak is honest.
- **A memory limit** (cgroup, or compose `mem_limit`), so a leak ends in a visible restart
  rather than host swap.
- **Core dumps:** no core size limit for the relay, and `kernel.core_pattern` pointed at a
  mounted path. Ubuntu's apport discards crashes inside containers.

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
  `UserTasksMax` and the user slice's `TasksMax` at `infinity`.
- **One UDP socket per emulated viewer** (manual check). QUIC can carry many connections over
  one socket by connection ID, and some client stacks do. Then every viewer shares one 5-tuple,
  and each hash on the path puts them in one place: the load balancer's flow hash, the relay
  NIC's receive queue, the relay's `fq_codel` flow, and the worker thread of a relay that hashes
  source ports to threads (mvfst-based relays do). Compare the tool's socket count
  (`ss -uanp`) with its session count. Share a socket only to emulate viewers behind one NAT on
  purpose.
- **Source ports and addresses** (manual):
  - widen `net.ipv4.ip_local_port_range` (for example `1024 65535`) beyond about 28k sockets per
    destination address and port;
  - add source IPs only where something keys on the address: a load balancer that hashes on
    three or two tuples, a NIC that hashes UDP on addresses alone (`ethtool -n <if>
    rx-flow-hash udp4`; `ethtool -N <if> rx-flow-hash udp4 sdfn` adds the ports), or per-IP
    limits and DDoS rules. Several viewers per address is also what carrier-grade NAT looks like.
- **Connection tracking** (manual). A load generator running Docker or a stateful firewall
  tracks every UDP flow: add the same NOTRACK rules for the relay's port, or raise
  `net.netfilter.nf_conntrack_max`. `conntrack -S` and a "table full" line in `dmesg` show the
  ceiling.
- **UDP memory** (manual). Thousands of sockets share `udp_mem`; size it for the bytes they hold
  at once and watch `UDP: ... mem` in `/proc/net/sockstat` during a ramp.
- **CPU headroom.** Keep the busiest load-generator thread, not the average, below about 85% at
  any reported point (guide §14). Keep load processes off the NIC interrupt cores and watch
  steal.
- **Bounded receive queues** in the tool. An unbounded per-subscriber queue turns client
  overload into memory growth and a late collapse that looks like the relay's (guide §9.3).
- **Clock** (tune on AWS, manual elsewhere): chrony against the cloud's link-local server on
  every host that stamps latency (guide §8.4).
- **Load that looks like viewers** (manual): per-viewer rate caps and a spread of delay on the
  load generator's ingress make the relay pace and queue as it does in production. Without
  them every viewer is a multi-Gbps neighbour (guide §6.1).

## 5. Cloud platform

- **Bandwidth comes with cores.** OCI's E5 flex shapes sell 1 Gbps per OCPU; AWS "up to"
  bandwidth is a burst over a lower baseline. Check the shape's published figure (`oci compute
  shape list`, `aws ec2 describe-instance-types`) and measure the path (README, "The one rule").
- **Packets per second binds before bandwidth** on this workload. OCI publishes no PPS limits. On
  AWS the ENA driver counts the allowances it enforces: `ethtool -S <if> | grep
  allowance_exceeded` covers bandwidth, PPS, connection tracking and link-local traffic.
- **SR-IOV networking.** On OCI choose `VFIO` over paravirtualized (a deployment's
  `network_type`; Arm images default to paravirtualized). **Measured:** paravirtualized NIC work
  shows up as steal in the guest and costs relay capacity; SR-IOV removed it. AWS ENA is
  SR-IOV already.
- **Stateless rules for the relay's port** where the cloud offers them (OCI security lists), so
  the platform does not track every flow.
- **A quiet image.** Stop agents that wake on their own during a run: the OCI Cloud Agent snap,
  `irqbalance`, scheduled package updates. **Measured:** `unattended-upgrades` with
  `needrestart` restarted a relay after a library update; hold it for a test window.
- **One time daemon,** chrony against the link-local server (OCI `169.254.169.254`, AWS
  `169.254.169.123`). **Measured:** `systemd-timesyncd` and `chronyd` together fought over a
  clock and skewed cross-host timing.
- **Jumbo MTU** from DHCP: §2.

## 6. Containers and Kubernetes

- **Host networking** for the relay and the load generators. A bridge network adds NAT and
  connection tracking per packet, hides the client's address, and gives the container its own
  `udp_rmem_min`, `udp_wmem_min` and `optmem_max`; set those through compose `sysctls:` when the
  host network is not an option.
- Pin CPUs (`cpuset`), and set `ulimits` (`nofile`, `core`) and a memory limit in the service
  definition.
- **Kubernetes:**
  - relay pods on the host network, or on the cloud's native pod networking with no overlay;
  - the cloud's network (L4) load balancer with `externalTrafficPolicy: Local`, which keeps the
    client's address and skips kube-proxy's extra hop (with `Cluster` the source is rewritten);
    on OCI, `oci.oraclecloud.com/load-balancer-type: "nlb"`;
  - a load-balancer hash that includes ports (OCI's default `FIVE_TUPLE`) unless address
    affinity is the point;
  - check that the load balancer's UDP flow timeout outlasts the QUIC idle timeout, or live
    sessions get rehashed;
  - node settings (§1–3) from the node image or a privileged DaemonSet; per-pod network sysctls
    need the kubelet's `allowedUnsafeSysctls`;
  - exclusive cores through the kubelet's static CPU manager policy and integer CPU requests.

## 7. Verify

After every boot, resize and apply, and with every result:

```sh
./bin/testbed-tune.sh --check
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
