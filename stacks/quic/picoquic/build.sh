#!/usr/bin/env bash
# Builds picotls and picoquic as aiopquic builds them, then the driver.
#
#   OPENSSL_ROOT_DIR  OpenSSL 3.5 build or install tree (required)
#   AIOPQUIC_DIR      aiopquic checkout: picoquic/picotls commits and patches/ are taken from it.
#                     Unset: aiopquic is fetched from GitHub at AIOPQUIC_REF.
#   AIOPQUIC_REF      aiopquic commit used when AIOPQUIC_DIR is unset (default: tag v0.8.0rc5)
#   JOBS              parallel build jobs (default: all cores)
#
# Output: build/bin/{server,client,picoquicdemo}. Re-running starts from clean source trees.
set -euo pipefail
export LC_ALL=C

HERE="$(cd "$(dirname "$0")" && pwd)"
B="${HERE}/build"
SRC="${B}/src"
BIN="${B}/bin"
JOBS="${JOBS:-$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)}"
AIOPQUIC_REF="${AIOPQUIC_REF:-dd35a68567a589499bece60e6bc77594981289e0}"
AIOPQUIC_URL="https://github.com/gmarzot/aiopquic.git"
PICOQUIC_URL="https://github.com/private-octopus/picoquic.git"
PICOTLS_URL="https://github.com/h2o/picotls.git"
PICOTEST_URL="https://github.com/h2o/picotest.git"

: "${OPENSSL_ROOT_DIR:?set OPENSSL_ROOT_DIR to an OpenSSL 3.5 build or install tree}"
OPENSSL_ROOT_DIR="$(cd "${OPENSSL_ROOT_DIR}" && pwd)"
OPENSSL_LIB=""
for d in "${OPENSSL_ROOT_DIR}" "${OPENSSL_ROOT_DIR}/lib64" "${OPENSSL_ROOT_DIR}/lib"; do
    if [ -e "${d}/libcrypto.so" ]; then OPENSSL_LIB="${d}"; break; fi
done
[ -n "${OPENSSL_LIB}" ] || { echo "no libcrypto.so under ${OPENSSL_ROOT_DIR}" >&2; exit 1; }

mkdir -p "${SRC}" "${BIN}"

# Shallow-fetch one commit into dir from url.
fetch_commit() {
    local dir="$1" url="$2" commit="$3"
    [ -d "${dir}/.git" ] || git init -q "${dir}"
    if ! git -C "${dir}" cat-file -e "${commit}^{commit}" 2>/dev/null; then
        git -C "${dir}" fetch -q --depth 1 "${url}" "${commit}"
    fi
    git -C "${dir}" checkout -q --force --detach "${commit}"
    git -C "${dir}" clean -qfdx
}

if [ -z "${AIOPQUIC_DIR:-}" ]; then
    AIOPQUIC_DIR="${SRC}/aiopquic"
    fetch_commit "${AIOPQUIC_DIR}" "${AIOPQUIC_URL}" "${AIOPQUIC_REF}"
fi
AIOPQUIC_DIR="$(cd "${AIOPQUIC_DIR}" && pwd)"
PICOQUIC_COMMIT="$(git -C "${AIOPQUIC_DIR}" rev-parse HEAD:third_party/picoquic)"
PICOTLS_COMMIT="$(git -C "${AIOPQUIC_DIR}" rev-parse HEAD:third_party/picotls)"

# A local submodule that holds the commit is used as the source; GitHub otherwise.
source_for() {
    local sub="${AIOPQUIC_DIR}/third_party/$1" commit="$2" url="$3"
    if git -C "${sub}" cat-file -e "${commit}^{commit}" 2>/dev/null; then
        echo "${sub}"
    else
        echo "${url}"
    fi
}
fetch_commit "${SRC}/picoquic" "$(source_for picoquic "${PICOQUIC_COMMIT}" "${PICOQUIC_URL}")" "${PICOQUIC_COMMIT}"
fetch_commit "${SRC}/picotls" "$(source_for picotls "${PICOTLS_COMMIT}" "${PICOTLS_URL}")" "${PICOTLS_COMMIT}"
# picotls's CMake lists its test programs, which need the picotest submodule.
PICOTEST_COMMIT="$(git -C "${SRC}/picotls" rev-parse HEAD:deps/picotest)"
fetch_commit "${SRC}/picotls/deps/picotest" \
    "$(source_for picotls/deps/picotest "${PICOTEST_COMMIT}" "${PICOTEST_URL}")" "${PICOTEST_COMMIT}"

PATCHES=()
for p in "${AIOPQUIC_DIR}"/patches/*.patch; do
    [ -e "${p}" ] || continue
    git -C "${SRC}/picoquic" apply "${p}"
    PATCHES+=("$(basename "${p}")")
done

# aiopquic's default (AIOPQUIC_PERF=1) flags.
CFLAGS_PERF="-O3 -DNDEBUG -march=native -flto -fno-plt"
case "$(uname -m)" in
    x86_64|amd64) FUSION=ON ;;
    *) FUSION=OFF ;;
esac

PTLS_B="${B}/picotls-build"
cmake -S "${SRC}/picotls" -B "${PTLS_B}" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
    -DCMAKE_C_FLAGS_RELEASE="${CFLAGS_PERF}" \
    "-UOPENSSL_*" -DOPENSSL_ROOT_DIR="${OPENSSL_ROOT_DIR}" \
    -DWITH_FUSION="${FUSION}" >/dev/null
PTLS_TARGETS=(picotls-core picotls-openssl picotls-minicrypto)
[ "${FUSION}" = ON ] && PTLS_TARGETS+=(picotls-fusion)
cmake --build "${PTLS_B}" -j "${JOBS}" --target "${PTLS_TARGETS[@]}"

FUSION_ARGS=(-DPTLS_WITH_FUSION="${FUSION}")
[ "${FUSION}" = ON ] && FUSION_ARGS+=(-DPTLS_FUSION_LIBRARY="${PTLS_B}/libpicotls-fusion.a")

PQ_B="${B}/picoquic-build"
cmake -S "${SRC}/picoquic" -B "${PQ_B}" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
    -DCMAKE_C_FLAGS_RELEASE="${CFLAGS_PERF}" \
    "-UOPENSSL_*" -DOPENSSL_ROOT_DIR="${OPENSSL_ROOT_DIR}" \
    -Dpicoquic_BUILD_TESTS=ON \
    -DBUILD_DEMO=ON -DBUILD_HTTP=ON -DBUILD_LOGLIB=ON -DBUILD_LOGREADER=OFF \
    -DDISABLE_DEBUG_PRINTF=ON \
    -DPTLS_INCLUDE_DIR="${SRC}/picotls/include" \
    -DPTLS_CORE_LIBRARY="${PTLS_B}/libpicotls-core.a" \
    -DPTLS_OPENSSL_LIBRARY="${PTLS_B}/libpicotls-openssl.a" \
    -DPTLS_MINICRYPTO_LIBRARY="${PTLS_B}/libpicotls-minicrypto.a" \
    "${FUSION_ARGS[@]}" >/dev/null
cmake --build "${PQ_B}" -j "${JOBS}" --target picoquic-core picoquicdemo
PQ_LIB="$(find "${PQ_B}" -name libpicoquic-core.a -print -quit)"
cp "$(find "${PQ_B}" -name picoquicdemo -type f -perm -u+x -print -quit)" "${BIN}/picoquicdemo"

OSSL_VERSION="$(sed -n 's/^# *define OPENSSL_FULL_VERSION_STR "\(.*\)"/\1/p' "${OPENSSL_ROOT_DIR}/include/openssl/opensslv.h")"
AIOPQUIC_COMMIT="$(git -C "${AIOPQUIC_DIR}" rev-parse HEAD)"
DRV_BUILD="picoquic ${PICOQUIC_COMMIT:0:12}, picotls ${PICOTLS_COMMIT:0:12}, aiopquic ${AIOPQUIC_COMMIT:0:12} with ${#PATCHES[@]} patches, OpenSSL ${OSSL_VERSION}, fusion ${FUSION}"

PTLS_LIBS=("${PTLS_B}/libpicotls-openssl.a" "${PTLS_B}/libpicotls-minicrypto.a")
[ "${FUSION}" = ON ] && PTLS_LIBS+=("${PTLS_B}/libpicotls-fusion.a")
PTLS_LIBS+=("${PTLS_B}/libpicotls-core.a")
for prog in server client; do
    # shellcheck disable=SC2086
    ${CC:-cc} ${CFLAGS_PERF} -std=gnu11 -Wall -Wextra -Wno-unused-parameter -DDISABLE_DEBUG_PRINTF \
        "-DDRV_BUILD=\"${DRV_BUILD}\"" \
        -I"${SRC}/picoquic/picoquic" -I"${SRC}/picotls/include" -I"${OPENSSL_ROOT_DIR}/include" \
        -o "${BIN}/${prog}" "${HERE}/${prog}.c" "${HERE}/common.c" \
        "${PQ_LIB}" "${PTLS_LIBS[@]}" \
        -L"${OPENSSL_LIB}" -Wl,-rpath,"${OPENSSL_LIB}" -lssl -lcrypto -lpthread -lm
done

{
    echo "aiopquic=${AIOPQUIC_COMMIT}"
    echo "picoquic=${PICOQUIC_COMMIT}"
    echo "picotls=${PICOTLS_COMMIT}"
    echo "patches=${PATCHES[*]}"
    echo "cflags=${CFLAGS_PERF}"
    echo "fusion=${FUSION}"
    echo "openssl=${OSSL_VERSION} (${OPENSSL_ROOT_DIR})"
    echo "cc=$(${CC:-cc} --version | head -1)"
} > "${BIN}/BUILD-INFO"
cat "${BIN}/BUILD-INFO"
