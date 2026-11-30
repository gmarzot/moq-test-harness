#!/usr/bin/env bash
# Build the aiomoqt image (build/aiomoqt.Dockerfile): aiomoqt's relay and load tools on
# Oracle Linux 9 with the harness's CPython build. Hosts run it with AIOMOQT_IMAGE set.
#
#   ./bin/image-build.sh                           # build here
#   ./bin/image-build.sh --host opc@203.0.113.10   # build on that host (its CPU family)
#   ./bin/image-build.sh --push                    # then push to IMAGE_REPO
#
# Settings (environment or .env):
#   IMAGE_REPO      where the image is tagged and pushed (default moqbench-aiomoqt)
#   AIOMOQT, AIOPQUIC   versions to install (AIOMOQT default 0.14.1; AIOPQUIC as aiomoqt pins)
#   TUNE            compiler CPU flag, e.g. -march=znver4 (E5) or -march=znver5 (E6);
#                   default -march=x86-64-v3, or -mcpu=neoverse-n1 on arm64
#   BASE_IMAGE      the Oracle Linux 9 base, e.g. a mirror of oraclelinux:9-slim
#   PYTHON_TARBALL  a Python-<version>.tar.xz to use instead of fetching it
#   WHEELS          a folder of wheels pip prefers over the index
#   PIP_INDEX_URL   a package index to use instead of PyPI
# A push needs the builder logged in to the registry (docker login). The pushed
# reference with its digest is printed last: use it as AIOMOQT_IMAGE.
set -euo pipefail
ROOT=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
source "$ROOT/lib/dotenv.sh"
HOST=local PUSH=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --host) HOST=${2:?--host needs user@host}; shift 2 ;;
    --push) PUSH=1; shift ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
AIOMOQT=${AIOMOQT:-0.14.1} AIOPQUIC=${AIOPQUIC:-} TUNE=${TUNE:-}
REPO=${IMAGE_REPO:-moqbench-aiomoqt}
PYV=$(sed -n 's/^ARG PYTHON_VERSION=//p' "$ROOT/build/aiomoqt.Dockerfile")
TAG=$AIOMOQT-py$PYV${TUNE:+-${TUNE#*=}}
IMAGE=$REPO:$TAG

STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
cp "$ROOT/build/aiomoqt.Dockerfile" "$STAGE/Dockerfile"
mkdir -p "$STAGE/python" "$STAGE/wheels"; touch "$STAGE/python/.keep" "$STAGE/wheels/.keep"
[[ -z ${PYTHON_TARBALL:-} ]] || cp "$PYTHON_TARBALL" "$STAGE/python/"
[[ -z ${WHEELS:-} ]] || cp "$WHEELS"/*.whl "$STAGE/wheels/"

ARGS=(--build-arg "AIOMOQT=$AIOMOQT" --label "org.moqbench.aiomoqt=$AIOMOQT")
[[ -z $AIOPQUIC ]] || ARGS+=(--build-arg "AIOPQUIC=$AIOPQUIC")
[[ -z $TUNE ]] || ARGS+=(--build-arg "TUNE=$TUNE")
[[ -z ${BASE_IMAGE:-} ]] || ARGS+=(--build-arg "BASE=$BASE_IMAGE")
[[ -z ${PIP_INDEX_URL:-} ]] || ARGS+=(--build-arg "PIP_INDEX_URL=$PIP_INDEX_URL")
printf -v BUILD '%q ' docker build -t "$IMAGE" "${ARGS[@]}"
DIR=moqbench-build/aiomoqt-image

if [[ $HOST == local ]]; then
  docker build -t "$IMAGE" "${ARGS[@]}" "$STAGE"
  (( PUSH )) && docker push -q "$IMAGE" >/dev/null
  DIGEST=$(docker image inspect --format '{{join .RepoDigests "\n"}}' "$IMAGE" | head -1)
else
  tar -C "$STAGE" -cf - . | ssh -o StrictHostKeyChecking=accept-new "$HOST" "rm -rf $DIR && mkdir -p $DIR && tar -C $DIR -xf -"
  ssh "$HOST" "$(<"$ROOT/lib/hostos.sh")
set -e
command -v docker >/dev/null || pkg_install docker
sudo $BUILD $DIR
if [ $PUSH = 1 ]; then sudo docker push -q $IMAGE >/dev/null; fi"
  DIGEST=$(ssh "$HOST" "sudo docker image inspect --format '{{join .RepoDigests \"\\n\"}}' $IMAGE | head -1")
fi
echo "built $IMAGE (aiomoqt $AIOMOQT, Python $PYV, tune ${TUNE:-default})"
(( PUSH )) && echo "AIOMOQT_IMAGE=${DIGEST:-$IMAGE}"
exit 0
