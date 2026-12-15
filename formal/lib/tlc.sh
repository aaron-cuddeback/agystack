#!/bin/sh
# Runs TLC on one config and checks the outcome.
#   tlc.sh --ensure-jar
#   tlc.sh --print-jar
#   tlc.sh [--allow-open-bugs] <folder> <Module> <config> holds
#   tlc.sh [--allow-open-bugs] <folder> <Module> <config> breaks:<Rule>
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

allow_open_bugs=0
ensure_jar_only=0
print_jar_only=0
extra=""
dir=""
module=""
cfg=""
want=""
for arg in "$@"; do
  if [ "${arg}" = "--allow-open-bugs" ]; then
    allow_open_bugs=1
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
  echo "usage: tlc.sh [--allow-open-bugs] <folder> <Module> <config> <holds|breaks:Rule>" >&2
  exit 2
fi

jar=${TLA2TOOLS_JAR:-${TLA2TOOLS:-}}
if [ -n "${jar}" ]; then
  if [ ! -f "${jar}" ]; then
    echo "FAIL  TLA2TOOLS_JAR does not exist: ${jar}" >&2
    exit 2
  fi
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
  printf '%s\n' "${jar}"
  exit 0
fi
if [ "${ensure_jar_only}" -eq 1 ]; then
  exit 0
fi

tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT
out=$(cd "${dir}" && "${JAVA:-java}" -XX:+UseParallelGC -Djava.io.tmpdir="${tmp}" -cp "${jar}" tlc2.TLC -workers 1 -metadir "${tmp}/states" -config "${cfg}" "${module}.tla" 2>&1) || true
states=$(printf '%s\n' "${out}" | sed -n 's/.* \([0-9,]*\) distinct states found.*/\1/p' | tail -1)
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
      if ($0 ~ /^(SPECIFICATION|INIT|NEXT|CONSTANTS?|INVARIANTS?|CONSTRAINTS?|ACTION_CONSTRAINTS?|SYMMETRY|VIEW|ALIAS|POSTCONDITION|CHECK_DEADLOCK)\b/) {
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
  got=breaks:$(printf '%s\n' "${out}" | sed -n 's/^Error: Invariant \([A-Za-z0-9_]*\) is violated.*/\1/p' | head -1)
fi

case "${cfg}" in
  *-open-*)
    if [ "${got}" = "${want}" ]; then
      echo "OPEN_BUG  ${cfg} breaks ${want#breaks:}"
      echo "RESULT: OPEN_BUG"
      if [ "${allow_open_bugs}" -eq 1 ]; then
        exit 0
      fi
      exit 3
    fi
    ;;
  *) ;;
esac

if [ "${got}" = "${want}" ]; then
  case "${want}" in
    holds) echo "ok    ${cfg} holds (${states} distinct states)" ;;
    *) echo "ok    ${cfg} breaks ${want#breaks:}, as it must" ;;
  esac
  exit 0
fi

echo "FAIL  ${cfg}: wanted ${want}, got ${got:-an error}"
printf '%s\n' "${out}" | sed -n '/^Error:/,$p' | head -60
exit 1
