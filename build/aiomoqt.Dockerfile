# aiomoqt (relay and load tools) on Oracle Linux 9 with its own CPython: clang with the
# tail-call interpreter, PGO, thin LTO, no shared libpython, frame pointers kept for perf.
# TUNE targets the CPU family that runs the image, and PGO runs what it builds, so build
# on that family. bin/image-build.sh stages the context: python/ may carry the CPython
# tarball and wheels/ aiomoqt and aiopquic wheels, for builds that cannot fetch them.
ARG BASE=docker.io/library/oraclelinux:9-slim

FROM ${BASE} AS python
ARG PYTHON_VERSION=3.14.10
ARG PYTHON_SHA256=de414a57119abef52784d8993e341d53aed635fc2b05c2607d9f98a2c5b72032
ARG PYTHON_URL=https://www.python.org/ftp/python
ARG TUNE
ARG TARGETARCH
RUN microdnf -y --enablerepo=ol9_codeready_builder install clang compiler-rt lld llvm make tar xz \
        findutils bzip2-devel gdbm-devel libffi-devel libuuid-devel libzstd-devel ncurses-devel \
        openssl-devel readline-devel sqlite-devel xz-devel zlib-devel \
    && microdnf clean all
COPY python/ /python/
RUN f=/python/Python-$PYTHON_VERSION.tar.xz \
    && { [ -f "$f" ] || curl -fsSL -o "$f" "$PYTHON_URL/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz"; } \
    && echo "$PYTHON_SHA256  $f" | sha256sum -c - \
    && mkdir /src && tar -xf "$f" -C /src --strip-components=1
WORKDIR /src
RUN tune=${TUNE:-$([ "$TARGETARCH" = arm64 ] && echo -mcpu=neoverse-n1 || echo -march=x86-64-v3)} \
    && ./configure CC=clang LDFLAGS=-fuse-ld=lld \
        --enable-option-checking=fatal --enable-optimizations --with-lto=thin \
        --with-tail-call-interp --with-ensurepip \
    && make -j"$(nproc)" EXTRA_CFLAGS="$tune -fno-omit-frame-pointer -mno-omit-leaf-frame-pointer" \
    && make install \
    && find /usr/local -depth -type d \( -name test -o -name tests -o -name idle_test \) \
        -exec rm -rf {} + \
    && find /usr/local -name 'libpython*.a' -delete \
    && ln -s python3 /usr/local/bin/python \
    && ln -s pip3 /usr/local/bin/pip \
    && echo "$tune" > /usr/local/lib/moqbench-tune

FROM ${BASE}
ARG AIOMOQT=0.14.1
ARG AIOPQUIC
ARG PIP_INDEX_URL
RUN microdnf -y install bzip2-libs gdbm-libs libffi libuuid libzstd ncurses-libs openssl-libs \
        readline sqlite-libs xz-libs zlib procps-ng \
    && microdnf clean all
COPY --from=python /usr/local /usr/local
COPY wheels/ /wheels/
RUN pip install --no-cache-dir --root-user-action=ignore --find-links /wheels \
        "aiomoqt==$AIOMOQT" ${AIOPQUIC:+"aiopquic==$AIOPQUIC"} \
    && rm -rf /wheels
RUN python -c "import sys, sysconfig; \
import bz2, compression.zstd, ctypes, dbm.gnu, lzma, readline, sqlite3, ssl, uuid, zlib; \
import aiomoqt, aiopquic; \
get = sysconfig.get_config_var; \
assert get('Py_TAIL_CALL_INTERP') == 1, 'no tail-call interpreter'; \
assert not get('Py_ENABLE_SHARED'), 'shared libpython'; \
print(sys.version)" \
    && command -v aiomoqt-relay

CMD ["python3"]
