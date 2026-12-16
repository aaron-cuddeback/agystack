#!/bin/sh
set -u
cd "$(cd "$(dirname "$0")" && pwd)" || exit 1

allow_open=""
if [ "${1:-}" = "--allow-open-bugs" ]; then
  allow_open="--allow-open-bugs"
elif [ -n "${1:-}" ]; then
  echo "usage: check.sh [--allow-open-bugs]" >&2
  exit 2
fi

here=$(pwd)
tlc="${here}/../lib/tlc.sh"
fail=0
open_bug=0
tlc_holds_passed=0
mutation_checks_passed=0
trace_checks_passed=0

if [ -n "${FORMAL_PROOF_DIR:-}" ]; then
  case "${FORMAL_PROOF_DIR}" in
    /*) ;;
    *)
      echo "FORMAL_PROOF_DIR must be an absolute path: ${FORMAL_PROOF_DIR}" >&2
      exit 1
      ;;
  esac
  if [ -L "${FORMAL_PROOF_DIR}" ]; then
    echo "FORMAL_PROOF_DIR must not be a symlink: ${FORMAL_PROOF_DIR}" >&2
    exit 1
  fi
  if ! mkdir -p "${FORMAL_PROOF_DIR}"; then
    echo "FORMAL_PROOF_DIR could not be created: ${FORMAL_PROOF_DIR}" >&2
    exit 1
  fi
  if [ -L "${FORMAL_PROOF_DIR}" ] || [ ! -d "${FORMAL_PROOF_DIR}" ]; then
    echo "FORMAL_PROOF_DIR must be a regular directory: ${FORMAL_PROOF_DIR}" >&2
    exit 1
  fi
  stale_proof="${FORMAL_PROOF_DIR}/mailbox.proof.json"
  if [ -L "${stale_proof}" ] || [ -e "${stale_proof}" ]; then
    rm -f -- "${stale_proof}" || {
      echo "could not remove stale formal proof: ${stale_proof}" >&2
      exit 1
    }
  fi
fi

sh "${tlc}" --ensure-jar || fail=1

worker_client="${here}/../lib/tlc_worker_client.py"
worker_dir=""
worker_socket=""
worker_pid_file=""
worker_started=0

cleanup_worker() {
  if [ "${worker_started}" -eq 1 ] && [ -n "${worker_socket}" ] && [ -f "${worker_client}" ]; then
    worker_started=0
    python3 "${worker_client}" stop --socket "${worker_socket}" --pid-file "${worker_pid_file}" >/dev/null 2>&1 || true
  fi
  if [ -n "${worker_dir}" ] && [ -d "${worker_dir}" ]; then
    rm -rf -- "${worker_dir}"
    worker_dir=""
  fi
}

on_signal() {
  sig=$1
  trap - EXIT INT TERM
  cleanup_worker
  case "${sig}" in
    INT) exit 130 ;;
    TERM) exit 143 ;;
    *) exit 1 ;;
  esac
}

is_ci=0
case "${CI:-}" in
  [Tt][Rr][Uu][Ee]|1|[Yy][Ee][Ss]) is_ci=1 ;;
  *) ;;
esac

if [ "${fail}" -eq 0 ] && [ "$(uname -s)" = "Linux" ] && [ "${AGYSTACK_TLC_WORKER:-0}" = "1" ] && [ "${is_ci}" -eq 0 ] && [ -z "${AGYSTACK_TLC_WORKER_SOCKET:-}" ] && [ -f "${worker_client}" ] && command -v python3 >/dev/null 2>&1; then
  base_tmp=${TMPDIR:-}
  base_tmp=${base_tmp%/}
  worker_dir=""
  if [ -n "${base_tmp}" ] && [ -d "${base_tmp}" ]; then
    case "${#base_tmp}" in
      [0-9]|[1-6][0-9]|7[0-5])
        worker_dir=$(mktemp -d "${base_tmp}/agy-tlc.XXXXXX" 2>/dev/null) || worker_dir=""
        ;;
      *)
        worker_dir=$(unset TMPDIR; mktemp -d 2>/dev/null) || worker_dir=""
        ;;
    esac
  else
    worker_dir=$(unset TMPDIR; mktemp -d 2>/dev/null) || worker_dir=""
  fi
  if [ -n "${worker_dir}" ]; then
    worker_socket="${worker_dir}/tlc.sock"
    worker_pid_file="${worker_dir}/worker.pid"
    worker_started=1
    trap 'cleanup_worker' EXIT
    trap 'on_signal INT' INT
    trap 'on_signal TERM' TERM
    if python3 "${worker_client}" start \
      --socket "${worker_socket}" \
      --pid-file "${worker_pid_file}" \
      --parent-pid "$$" >/dev/null 2>&1; then
      AGYSTACK_TLC_WORKER_SOCKET="${worker_socket}"
      AGYSTACK_TLC_WORKER_MANAGED="1"
      AGYSTACK_TLC_WORKER_PID_FILE="${worker_pid_file}"
      AGYSTACK_TLC_WORKER_PARENT_PID="$$"
      export AGYSTACK_TLC_WORKER_SOCKET AGYSTACK_TLC_WORKER_MANAGED AGYSTACK_TLC_WORKER_PID_FILE AGYSTACK_TLC_WORKER_PARENT_PID
    else
      cleanup_worker
    fi
  fi
fi

run_tlc() {
  rc=0
  if [ -n "${allow_open}" ]; then
    sh "${tlc}" "${allow_open}" "${here}" "$1" "$2" "$3" || rc=$?
  else
    sh "${tlc}" "${here}" "$1" "$2" "$3" || rc=$?
  fi
  if [ "${rc}" -eq 3 ]; then
    open_bug=1
  elif [ "${rc}" -ne 0 ]; then
    fail=1
  else
    case "$3" in
      holds)
        tlc_holds_passed=$((tlc_holds_passed + 1))
        ;;
      breaks:*)
        case "$2" in
          *-open-*) ;;
          *) mutation_checks_passed=$((mutation_checks_passed + 1)) ;;
        esac
        ;;
    esac
  fi
}

echo "== trace conformance (real StorageMessenger vs MailboxProtocol.tla)"
if python3 - "${here}" <<'PY'
import io
import sys
import unittest
from pathlib import Path

formal_dir = Path(sys.argv[1])
sys.path.insert(0, str(formal_dir))
loader = unittest.TestLoader()
suite = loader.discover(start_dir=str(formal_dir), pattern="trace_conformance_test.py")
stream = io.StringIO()
runner = unittest.TextTestRunner(stream=stream, verbosity=2)
result = runner.run(suite)
sys.stdout.write(stream.getvalue())
if (
    result.testsRun <= 0
    or result.failures
    or result.errors
    or result.skipped
    or result.unexpectedSuccesses
):
    raise SystemExit(
        f"trace_conformance_test failed: run={result.testsRun}, "
        f"failures={len(result.failures)}, errors={len(result.errors)}, "
        f"skipped={len(result.skipped)}, xpass={len(result.unexpectedSuccesses)}"
    )
PY
then
  trace_checks_passed=$((trace_checks_passed + 1))
else
  fail=1
fi

echo "== model (MailboxProtocol.tla)"
run_tlc MailboxProtocol MailboxProtocol.cfg holds
run_tlc MailboxProtocol MailboxProtocol-mut-no-cas.cfg breaks:SteerSeqUnique
run_tlc MailboxProtocol MailboxProtocol-open-early-ack.cfg breaks:NoLostAckedSteer
run_tlc MailboxProtocol MailboxProtocol-open-q-overwrite.cfg breaks:NoQuestionOverwrite

if [ "${fail}" -ne 0 ]; then
  echo "RESULT: FAIL"
  exit 1
fi
if [ "${open_bug}" -ne 0 ]; then
  echo "RESULT: OPEN_BUG"
  exit 1
fi

if [ -n "${FORMAL_PROOF_DIR:-}" ]; then
  repo_root=$(cd "${here}/../.." && pwd)
  if ! head_sha=$(git -C "${repo_root}" rev-parse HEAD) || [ -z "${head_sha}" ]; then
    echo "RESULT: FAIL"
    exit 1
  fi
  if ! wt_status=$(git -C "${repo_root}" status --porcelain --untracked-files=all); then
    echo "RESULT: FAIL"
    exit 1
  fi
  if [ -z "${wt_status}" ]; then
    clean_worktree="true"
  else
    clean_worktree="false"
  fi
  proof_file="${FORMAL_PROOF_DIR}/mailbox.proof.json"
  if [ -L "${proof_file}" ]; then
    echo "formal proof target must not be a symlink: ${proof_file}" >&2
    echo "RESULT: FAIL"
    exit 1
  fi
  if ! python3 - "${proof_file}" "mailbox" "${head_sha}" "${tlc_holds_passed}" "${mutation_checks_passed}" "${trace_checks_passed}" "${clean_worktree}" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

proof_path = Path(sys.argv[1])
proof_dir = proof_path.parent
if proof_dir.is_symlink() or not proof_dir.is_dir():
    raise SystemExit(1)
if proof_path.is_symlink():
    raise SystemExit(1)

payload = (
    json.dumps(
        {
            "kind": "formal-check",
            "model": sys.argv[2],
            "status": "PASS",
            "head_sha": sys.argv[3],
            "clean_worktree": sys.argv[7] == "true",
            "tlc_holds_passed": int(sys.argv[4]),
            "mutation_checks_passed": int(sys.argv[5]),
            "trace_checks_passed": int(sys.argv[6]),
        },
        indent=2,
    )
    + "\n"
).encode("utf-8")

tmp_path = None
try:
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=proof_dir,
        prefix=f".{proof_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        tmp_path = Path(handle.name)
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, proof_path)
    tmp_path = None
finally:
    if tmp_path is not None and tmp_path.exists():
        tmp_path.unlink()
PY
  then
    echo "RESULT: FAIL"
    exit 1
  fi
fi

echo "RESULT: PASS"
