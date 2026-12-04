#!/usr/bin/env bash
# Real-transport LMCache put check for a throwaway Linux runtime (for example
# a Colab GPU runtime). It installs Python packages into the current Python,
# so do not run it on a machine you keep.
#
#   bash colab_lmcache_real.sh [ref]
#
# Builds Stateguard at `ref`, fetches the fixed LMCache pin, installs NIXL, and
# runs adapters/lmcache/real_transport.py for each transport in TRANSPORTS.
set -u

ref=${1:-main}
repository=${STATEGUARD_REPOSITORY:-https://github.com/kernelworks-com/stateguard.git}
pin=217b1d8248fdf63e1c6eede75a3ac5cde998a7b7
repeat=${REPEAT:-5}
failures=${FAILURES:-50}
work=$(mktemp -d /tmp/stateguard-lmcache.XXXXXX)
log=${work}/log
mkdir -p "${log}"
failed=()

step() {
  local name=$1 limit=$2
  shift 2
  echo "== ${name}"
  timeout --kill-after=10 "${limit}" "$@" >"${log}/${name// /-}.txt" 2>&1
  local status=$?
  if [ "${status}" -ne 0 ]; then
    tail -n 25 "${log}/${name// /-}.txt"
    failed+=("${name} (exit ${status})")
  fi
  return "${status}"
}

step "clone stateguard" 300 git clone --quiet "${repository}" "${work}/src" &&
  step "checkout" 60 git -C "${work}/src" checkout --quiet "${ref}"

cmake_bin=cmake
if ! cmake --version 2>/dev/null | head -n1 |
  awk '{ split($3, v, "."); exit !(v[1] > 3 || (v[1] == 3 && v[2] >= 20)) }'; then
  step "install cmake" 300 python3 -m pip install --quiet 'cmake>=3.20,<4'
fi
step "configure" 300 "${cmake_bin}" -S "${work}/src" -B "${work}/build" -DCMAKE_BUILD_TYPE=Release &&
  step "build" 900 "${cmake_bin}" --build "${work}/build" --parallel 2 --target stateguard-check

mkdir -p "${work}/lmcache"
step "fetch lmcache" 300 bash -c "cd '${work}/lmcache' && git init --quiet &&
  git remote add origin https://github.com/LMCache/LMCache.git &&
  git fetch --quiet --depth 1 origin ${pin} && git checkout --quiet --detach FETCH_HEAD"
step "install python packages" 1200 python3 -m pip install --quiet 'nixl>=1.3.0' \
  pytest msgspec pyyaml psutil sortedcontainers cachetools blake3 prometheus_client \
  py-cpuinfo aiohttp requests numba aiofile pyzmq transformers cryptography pybind11 \
  'setuptools<81' setuptools_scm
step "build lmcache extension" 900 bash -c "cd '${work}/lmcache' &&
  NO_GPU_EXT=1 python3 setup.py build_ext --inplace"

run_transport() {
  local backend=$1 device=$2
  local name="real ${backend} ${device}"
  echo "== ${name}"
  (cd "${work}/src" && timeout --kill-after=10 1500 python3 -m adapters.lmcache.real_transport \
    --checkout "${work}/lmcache" --checker "${work}/build/stateguard-check" \
    --output "${log}/${backend}-${device}" --backend "${backend}" --device "${device}" \
    --repeat "${repeat}" --failures "${failures}") >"${log}/${backend}-${device}.txt" 2>&1
  local status=$?
  grep -v -E '^\[|LMCache (INFO|WARNING|DEBUG)' "${log}/${backend}-${device}.txt" | tail -n 60
  [ "${status}" -ne 0 ] && failed+=("${name} (exit ${status})")
}

# POSIX with a CPU buffer is the transport verified on Colab. Others can be
# tried with TRANSPORTS="POSIX:cpu GDS_MT:cpu"; GDS needs a filesystem that
# cuFile accepts, which Colab's overlay is not.
if [ ${#failed[@]} -eq 0 ]; then
  for transport in ${TRANSPORTS:-POSIX:cpu}; do
    run_transport "${transport%%:*}" "${transport##*:}"
  done
fi

echo
echo "===== Stateguard LMCache real-transport record ====="
echo "date (UTC):  $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "ref:         ${ref}"
echo "commit:      $(git -C "${work}/src" rev-parse HEAD 2>/dev/null || echo unknown)"
echo "lmcache:     $(git -C "${work}/lmcache" rev-parse HEAD 2>/dev/null || echo unknown)"
echo "os:          $(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME}" || uname -sr)"
echo "kernel:      $(uname -r)"
echo "filesystem:  $(findmnt -n -o FSTYPE -T /tmp 2>/dev/null || echo unknown) (/tmp)"
echo "gpu:         $(nvidia-smi --query-gpu=name,driver_version,memory.total \
  --format=csv,noheader 2>/dev/null || echo 'nvidia-smi unavailable')"
echo "python:      $(python3 --version 2>&1)"
echo "nixl:        $(python3 -m pip show nixl 2>/dev/null | sed -n 's/^Version: //p')"
echo "torch:       $(python3 -c 'import torch; print(torch.__version__)' 2>/dev/null)"
if [ ${#failed[@]} -eq 0 ]; then
  echo "result:      all steps succeeded"
else
  echo "result:      failed: ${failed[*]}"
fi
echo "logs:        ${log}"
[ ${#failed[@]} -eq 0 ]
