#!/bin/sh
# Runs TLC on one config and checks the outcome.
#   tlc.sh --ensure-jar
#   tlc.sh --print-jar
#   tlc.sh <folder> <Module> <config> holds
#   tlc.sh <folder> <Module> <config> breaks:<Rule>
# TLC 1.7.4 comes from $TLA2TOOLS_JAR / $TLA2TOOLS, or cached ~/.cache/h2f-tla or ~/.cache/agystack-tla, verified by sha256.
set -eu

EXPECTED_SHA256="936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

ensure_jar_only=0
print_jar_only=0
extra=""
dir=""
module=""
cfg=""
want=""
for arg in "$@"; do
  if [ "${arg}" = "--allow-open-bugs" ]; then
    echo "FAIL  --allow-open-bugs is forbidden in strict TLC verification" >&2
    exit 2
  elif [ "${arg}" = "--ensure-jar" ]; then
    ensure_jar_only=1
  elif [ "${arg}" = "--print-jar" ]; then
    print_jar_only=1
  elif [ -z "${dir}" ]; then
    dir=${arg}
  elif [ -z "${module}" ]; then
    module=${arg}
  elif [ -z "${cfg}" ]; then
    cfg=${arg}
  elif [ -z "${want}" ]; then
    want=${arg}
  else
    extra=${arg}
  fi
done
if [ "${ensure_jar_only}" -eq 0 ] && [ "${print_jar_only}" -eq 0 ] && { [ -n "${extra}" ] || [ -z "${want}" ]; }; then
  echo "usage: tlc.sh <folder> <Module> <config> <holds|breaks:Rule>" >&2
  exit 2
fi

jar=${TLA2TOOLS_JAR:-${TLA2TOOLS:-}}
if [ -n "${jar}" ]; then
  if [ ! -f "${jar}" ]; then
    echo "FAIL  TLA2TOOLS_JAR does not exist: ${jar}" >&2
    exit 2
  fi
  case "${jar}" in
    /*) ;;
    *) jar="$(cd "$(dirname "${jar}")" && pwd)/$(basename "${jar}")" ;;
  esac
  sum=$(sha256_file "${jar}")
  if [ "${sum}" != "${EXPECTED_SHA256}" ]; then
    echo "FAIL  ${jar} checksum mismatch" >&2
    exit 2
  fi
else
  cache_base=${XDG_CACHE_HOME:-${HOME}/.cache}
  h2f_jar=${cache_base}/h2f-tla/tla2tools-1.7.4.jar
  agy_cache=${cache_base}/agystack-tla
  agy_jar=${agy_cache}/tla2tools-1.7.4.jar
  if [ -f "${h2f_jar}" ]; then
    sum=$(sha256_file "${h2f_jar}")
    if [ "${sum}" = "${EXPECTED_SHA256}" ]; then
      jar=${h2f_jar}
    fi
  fi
  if [ -z "${jar}" ]; then
    jar=${agy_jar}
    if [ ! -f "${jar}" ]; then
      mkdir -p "${agy_cache}"
      tmp_part=$(mktemp "${jar}.part.XXXXXX")
      if ! curl -fsSL -o "${tmp_part}" https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar; then
        rm -f "${tmp_part}"
        exit 2
      fi
      sum=$(sha256_file "${tmp_part}")
      if [ "${sum}" != "${EXPECTED_SHA256}" ]; then
        echo "FAIL  tla2tools.jar checksum mismatch" >&2
        rm -f "${tmp_part}"
        exit 2
      fi
      mv "${tmp_part}" "${jar}"
    else
      sum=$(sha256_file "${jar}")
      if [ "${sum}" != "${EXPECTED_SHA256}" ]; then
        echo "FAIL  cached ${jar} checksum mismatch" >&2
        exit 2
      fi
    fi
  fi
fi

if [ "${print_jar_only}" -eq 1 ]; then
  case "$(uname -s 2>/dev/null || true)" in
    MINGW*|MSYS*|CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then
        jar="$(cygpath -m "${jar}")"
      fi
      ;;
  esac
  printf '%s\n' "${jar}"
  exit 0
fi
if [ "${ensure_jar_only}" -eq 1 ]; then
  exit 0
fi

java_bin=${JAVA:-java}
if ! command -v "${java_bin}" >/dev/null 2>&1; then
  echo "FAIL  Java executable not found: ${java_bin}" >&2
  exit 2
fi

tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT
ran_via_worker=0
out=""
worker_optin=${AGYSTACK_TLC_WORKER:-${H2F_TLC_WORKER:-0}}
worker_sock=${AGYSTACK_TLC_WORKER_SOCKET:-${H2F_TLC_WORKER_SOCKET:-}}
if [ "$(uname -s)" = "Linux" ] && [ "${worker_optin}" = "1" ] && [ -n "${worker_sock}" ]; then
  is_ci=0
  case "${CI:-}" in
    [Tt][Rr][Uu][Ee]|1|[Yy][Ee][Ss]) is_ci=1 ;;
    *) ;;
  esac
  script_dir=$(cd "$(dirname "$0")" && pwd)
  worker_client="${script_dir}/tlc_worker_client.py"
  if [ "${is_ci}" -eq 0 ] && [ -f "${worker_client}" ] && command -v python3 >/dev/null 2>&1; then
    abs_dir=$(cd "${dir}" && pwd)
    worker_rc=0
    out=$(python3 "${worker_client}" run \
      --socket "${worker_sock}" \
      --jar "${jar}" \
      --cwd "${abs_dir}" \
      --tmpdir "${tmp}" \
      -- -workers 1 -metadir "${tmp}/states" -config "${cfg}" "${module}.tla" 2>&1) || worker_rc=$?
    if [ "${worker_rc}" -ne 125 ] && [ "${worker_rc}" -ne 126 ] && [ "${worker_rc}" -ne 127 ] && [ -n "${out}" ] && ! printf '%s\n' "${out}" | grep -Eq '^(Traceback \(most recent call last\):|usage: )'; then
      ran_via_worker=1
    fi
  fi
fi

if [ "${ran_via_worker}" -eq 0 ]; then
  rm -rf "${tmp}/states"
  out=$(cd "${dir}" && "${java_bin}" -XX:+UseParallelGC -Djava.io.tmpdir="${tmp}" -cp "${jar}" tlc2.TLC -workers 1 -metadir "${tmp}/states" -config "${cfg}" "${module}.tla" 2>&1) || true
fi
states=$(printf '%s\n' "${out}" | sed -n 's/.* \([0-9,]*\) distinct states found.*/\1/p' | tail -n 1)
if printf '%s\n' "${out}" | grep -q 'No error has been found'; then
  got=holds
elif printf '%s\n' "${out}" | grep -q 'Temporal properties were violated'; then
  prop_name=$(awk '
    {
      sub(/\\\*.*/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      if ($0 == "") next
    }
    /^PROPERT(Y|IES)[[:space:]]*$/ { in_prop=1; next }
    /^PROPERT(Y|IES)[[:space:]]+/ {
      sub(/^PROPERT(Y|IES)[[:space:]]+/, "")
      split($0, a, /[[:space:]]+/)
      print a[1]
      exit
    }
    in_prop {
      if ($0 ~ /^(SPECIFICATION|INIT|NEXT|CONSTANTS?|INVARIANTS?|CONSTRAINTS?|ACTION_CONSTRAINTS?|SYMMETRY|VIEW|ALIAS|POSTCONDITION|CHECK_DEADLOCK)([[:space:]]|$)/) {
        in_prop=0
        next
      }
      split($0, a, /[[:space:]]+/)
      print a[1]
      exit
    }
  ' "${dir}/${cfg}")
  got="breaks:${prop_name}"
else
  got=breaks:$(printf '%s\n' "${out}" | sed -n 's/^Error: Invariant \([A-Za-z0-9_]*\) is violated.*/\1/p' | head -n 1)
fi

if [ "${got}" = "${want}" ]; then
  case "${want}" in
    holds) echo "ok    ${cfg} holds (${states} distinct states)" ;;
    *) echo "ok    ${cfg} breaks ${want#breaks:}, as it must" ;;
  esac
  exit 0
fi

echo "FAIL  ${cfg}: wanted ${want}, got ${got:-an error}"
printf '%s\n' "${out}" | sed -n '/^Error:/,$p' | head -n 60
exit 1
