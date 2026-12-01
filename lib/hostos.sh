# Package installs on testbed hosts, Ubuntu (apt) or Oracle Linux (dnf). Function
# definitions only: callers send this file's text, then a newline, ahead of the
# remote command that calls them.

# pkg_install <name>...: install the named packages. Names are generic; the case
# maps the ones whose distro names differ. EPEL-only ones are tried apart and
# only warn, so a missing optional package never stops the rest.
pkg_install() {
  local apt=() dnf=() epel=() n
  for n in "$@"; do
    case $n in
      perf)          apt+=(linux-tools-common linux-tools-generic); dnf+=(perf) ;;
      node-exporter) apt+=(prometheus-node-exporter); epel+=(golang-github-prometheus-node-exporter) ;;
      build)         apt+=(build-essential cmake pkg-config libssl-dev git)
                     dnf+=(gcc gcc-c++ make cmake pkgconf-pkg-config openssl-devel git) ;;
      gcc12)         apt+=(g++-12); dnf+=(gcc-toolset-13-gcc-c++) ;;
      python3-venv)  apt+=(python3-venv) ;;
      docker)        apt+=(docker.io); dnf+=(podman podman-docker) ;;
      buildx)        apt+=(docker-buildx) ;;
      gflags)        apt+=(libgflags2.2); epel+=(gflags) ;;
      jemalloc)      apt+=(libjemalloc2); epel+=(jemalloc) ;;
      *)             apt+=("$n"); dnf+=("$n") ;;
    esac
  done
  sudo cloud-init status --wait >/dev/null 2>&1 || true
  if command -v apt-get >/dev/null; then
    local a=(sudo NEEDRESTART_SUSPEND=1 DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 -y -q)
    "${a[@]}" install "${apt[@]}" >/dev/null 2>&1 || { "${a[@]}" update >/dev/null && "${a[@]}" install "${apt[@]}" >/dev/null; }
    return
  fi
  [[ ${#dnf[@]} -eq 0 ]] || sudo dnf -y -q install "${dnf[@]}" >/dev/null || return
  if [[ ${#epel[@]} -gt 0 ]]; then
    # Oracle's images carry the EPEL repo disabled; enable it for these packages only.
    local rel=epel-release repo=epel
    [[ -f /etc/oracle-release ]] && rel=oracle-epel-release-el$(rpm -E %rhel) repo=ol$(rpm -E %rhel)_developer_EPEL
    rpm -q "$rel" >/dev/null 2>&1 || sudo dnf -y -q install "$rel" >/dev/null 2>&1
    sudo dnf -y -q --enablerepo="$repo" install "${epel[@]}" >/dev/null 2>&1 ||
      echo "  $(hostname): ${epel[*]} not installed (EPEL)" >&2
  fi
}
