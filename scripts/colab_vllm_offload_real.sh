#!/usr/bin/env bash
# Real-transport vLLM P2P offload check for a throwaway Linux runtime (for
# example a Colab CPU runtime). It installs Python packages into the current
# Python, so do not run it on a machine you keep.
#
#   bash colab_vllm_offload_real.sh [ref]
#
# Builds Stateguard at `ref`, fetches the two vLLM pins, installs NIXL, and
# runs adapters/vllm_offload/real_transport.py on each pin.
set -u

ref=${1:-main}
repository=${STATEGUARD_REPOSITORY:-https://github.com/kernelworks-com/stateguard.git}
before=5d88c034f605fa10f4620f0c9c1322bfce9615ab
fixed=e2aabc8b1521aad382b439e6be4e740d8e8211eb
repeat=${REPEAT:-5}
mib=${MIB:-512}
work=$(mktemp -d /tmp/stateguard-vllm.XXXXXX)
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

for pin in "${before}" "${fixed}"; do
  mkdir -p "${work}/vllm-${pin}"
  step "fetch vllm ${pin:0:8}" 600 bash -c "cd '${work}/vllm-${pin}' && git init --quiet &&
    git remote add origin https://github.com/vllm-project/vllm.git &&
    git fetch --quiet --depth 1 origin ${pin} && git checkout --quiet --detach FETCH_HEAD"
done
# vLLM is imported from the checkouts, not installed or built.
step "install python packages" 1800 python3 -m pip install --quiet 'nixl>=1.4.1' pytest \
  -r "${work}/vllm-${fixed}/requirements/common.txt"

run_pin() {
  local pin=$1
  local name="real ${pin:0:8}"
  echo "== ${name}"
  (cd "${work}/src" && timeout --kill-after=10 1500 python3 -m adapters.vllm_offload.real_transport \
    --checkout "${work}/vllm-${pin}" \
    --upstream-tests "${work}/vllm-${fixed}/tests/v1/kv_offload/tiering/p2p/test_sessions.py" \
    --checker "${work}/build/stateguard-check" --output "${log}/${pin:0:8}" \
    --repeat "${repeat}" --mib "${mib}") >"${log}/${pin:0:8}.txt" 2>&1
  local status=$?
  grep -E '^(timeout-|[0-9a-f]{40} |violation|clean|inconclusive|unexpected|  |[0-9]+ )|Error|error' \
    "${log}/${pin:0:8}.txt" | tail -n 60
  [ "${status}" -ne 0 ] && failed+=("${name} (exit ${status})")
}

if [ ${#failed[@]} -eq 0 ]; then
  run_pin "${before}"
  run_pin "${fixed}"
fi

echo
echo "===== Stateguard vLLM offload real-transport record ====="
echo "date (UTC):  $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "ref:         ${ref}"
echo "commit:      $(git -C "${work}/src" rev-parse HEAD 2>/dev/null || echo unknown)"
echo "os:          $(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME}" || uname -sr)"
echo "kernel:      $(uname -r)"
echo "cpu:         $(nproc) cores, $(awk '/MemTotal/ { printf "%.1f GiB", $2 / 1048576 }' /proc/meminfo)"
echo "python:      $(python3 --version 2>&1)"
echo "nixl:        $(python3 -m pip show nixl 2>/dev/null | sed -n 's/^Version: //p')"
echo "torch:       $(python3 -c 'import torch; print(torch.__version__)' 2>/dev/null)"
echo "UCX_TLS:     ${UCX_TLS:-tcp (set by the runner)}"
if [ ${#failed[@]} -eq 0 ]; then
  echo "result:      all steps succeeded"
else
  echo "result:      failed: ${failed[*]}"
fi
echo "logs:        ${log}"
[ ${#failed[@]} -eq 0 ]
