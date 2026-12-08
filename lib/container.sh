# Relays and aiomoqt from container images on the hosts. Containers share the host's
# network, and ~/Projects and /tmp at the same paths, so the commands lib/run.sh builds
# run unchanged inside. Sourced by lib/run.sh; pure functions of their arguments plus
# RROOT and RELAY_CPUS.

RELAY_CONTAINER=moqbench-relay
LOADGEN_LABEL=moqbench=loadgen

# container_run relay|tool <image> [VAR=value ...]: the docker run prefix; the command
# follows it. --init: signals reach the command, which a container's PID 1 would ignore.
# relay: named, so stop_all can remove it, and pinned to RELAY_CPUS. tool: runs as the
# login user and labelled, so the harness kills and owns its output as for a host install.
# CONTAINER_PIDS_LIMIT and CONTAINER_SHM_SIZE, when set, replace the runtime's defaults.
container_run() {
  local kind=$1 image=$2 v
  shift 2
  local args=(sudo docker run --rm --init --network host --security-opt label=disable
              --ulimit nofile=1048576:1048576 -v "$RROOT:$RROOT" -v /tmp:/tmp -w "$RROOT")
  [[ -z ${CONTAINER_PIDS_LIMIT:-} ]] || args+=(--pids-limit "$CONTAINER_PIDS_LIMIT")
  [[ -z ${CONTAINER_SHM_SIZE:-} ]] || args+=(--shm-size "$CONTAINER_SHM_SIZE")
  for v in "$@"; do args+=(-e "$v"); done
  case $kind in
    relay) args+=(--name "$RELAY_CONTAINER"); [[ -z ${RELAY_CPUS:-} ]] || args+=(--cpuset-cpus "$RELAY_CPUS") ;;
    tool)  args+=(-i --label "$LOADGEN_LABEL" --user '$(id -u):$(id -g)') ;;
    *)     echo "container_run: relay or tool, not $kind" >&2; return 2 ;;
  esac
  echo "${args[*]} $image"
}

# image_relay_cmd <image> <command...>: a relay launch line for lib/run.sh's relay_cmd.
image_relay_cmd() {
  local image=$1
  shift
  echo "exec $(container_run relay "$image") $*"
}

# Shell that removes what container_run started; does nothing where no runtime is installed.
CONTAINER_STOP_RELAY="if command -v docker >/dev/null; then sudo -n docker rm -f $RELAY_CONTAINER >/dev/null 2>&1; fi"
CONTAINER_STOP_LOADGEN="if command -v docker >/dev/null; then sudo -n docker ps -q --filter label=$LOADGEN_LABEL | xargs -r sudo -n docker rm -f >/dev/null 2>&1; fi"
