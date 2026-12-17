#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

TEST_MODE=false
OUTPUT_DIR=""
ALLOW_MISSING_AGY=false
EXCEPTION_ID=""
EXCEPTIONS_FILE="${REPO_ROOT}/policy/exceptions.json"

usage() {
  cat <<'EOF'
Usage: package-plugin.sh [--test] [--output-dir <dir>] [--allow-missing-agy --exception-id <id>] [--exceptions-file <path>]

Options:
  --test                    Validate plugin.json, run agy validate, and verify archive invariants
  --output-dir <dir>        Write archive to <dir> instead of <repo>/dist
  --allow-missing-agy       Permit missing agy CLI during --test only with a valid active --exception-id
  --exception-id <id>       Active open waiver ID in policy/exceptions.json when --allow-missing-agy is used
  --exceptions-file <path>  Override policy/exceptions.json path (for testing)
  -h, --help                Show this help message and exit
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --test)
      TEST_MODE=true
      shift
      ;;
    --output-dir)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "Error: --output-dir requires a directory argument" >&2
        exit 1
      fi
      OUTPUT_DIR="$2"
      shift 2
      ;;
    --output-dir=*)
      OUTPUT_DIR="${1#--output-dir=}"
      if [[ -z "${OUTPUT_DIR}" ]]; then
        echo "Error: --output-dir requires a non-empty directory" >&2
        exit 1
      fi
      shift
      ;;
    --allow-missing-agy)
      ALLOW_MISSING_AGY=true
      shift
      ;;
    --exception-id)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "Error: --exception-id requires a waiver ID argument" >&2
        exit 1
      fi
      EXCEPTION_ID="$2"
      shift 2
      ;;
    --exception-id=*)
      EXCEPTION_ID="${1#--exception-id=}"
      if [[ -z "${EXCEPTION_ID}" ]]; then
        echo "Error: --exception-id requires a non-empty waiver ID" >&2
        exit 1
      fi
      shift
      ;;
    --exceptions-file)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "Error: --exceptions-file requires a path argument" >&2
        exit 1
      fi
      EXCEPTIONS_FILE="$2"
      shift 2
      ;;
    --exceptions-file=*)
      EXCEPTIONS_FILE="${1#--exceptions-file=}"
      if [[ -z "${EXCEPTIONS_FILE}" ]]; then
        echo "Error: --exceptions-file requires a non-empty path" >&2
        exit 1
      fi
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -n "${OUTPUT_DIR}" && "${OUTPUT_DIR}" != /* ]]; then
  OUTPUT_DIR="$(pwd)/${OUTPUT_DIR}"
fi
if [[ -n "${EXCEPTIONS_FILE}" && "${EXCEPTIONS_FILE}" != /* ]]; then
  EXCEPTIONS_FILE="$(pwd)/${EXCEPTIONS_FILE}"
fi

cd "${REPO_ROOT}" || exit 1

MANIFEST="${REPO_ROOT}/plugin.json"
if [[ ! -f "${MANIFEST}" ]]; then
  echo "Error: plugin.json not found in ${REPO_ROOT}" >&2
  exit 1
fi

MANIFEST_INFO=$(python3 -c '
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    data = json.load(f)
if not isinstance(data, dict):
    raise SystemExit("Error: plugin.json root must be a JSON object")
name = data.get("name")
version = data.get("version")
if not isinstance(name, str) or not name.strip():
    raise SystemExit("Error: plugin.json missing non-empty string \"name\"")
if not isinstance(version, str) or not version.strip():
    raise SystemExit("Error: plugin.json missing non-empty string \"version\"")
print(f"{name.strip()}\t{version.strip()}")
' "${MANIFEST}")
IFS=$'\t' read -r NAME VERSION <<< "${MANIFEST_INFO}"

build_archive() {
  local dest_dir="$1"
  mkdir -p "${dest_dir}"
  local archive="${dest_dir}/${NAME}-${VERSION}.zip"
  rm -f "${archive}"
  zip -r -q "${archive}" \
    plugin.json \
    README.md \
    LICENSE \
    assets/ \
    rules/ \
    agents/ \
    skills/ \
    agystack-models.md \
    agystack-runtime.json.example \
    hooks.json.example \
    -x "*.DS_Store" \
    -x "*__pycache__*" \
    -x "*.pyc" \
    -x "*.pyo" \
    -x "*.pytest_cache*" \
    -x "*/.pytest_cache/*" \
    -x "*/.pytest_cache*" \
    -x "*.ruff_cache*" \
    -x "*/.ruff_cache/*" \
    -x "*/.ruff_cache*" \
    -x "*.venv*" \
    -x "*/.venv/*" \
    -x "*/.venv*" \
    -x "*node_modules*" \
    -x "*.test.ts" \
    -x "*.test-helper.ts" \
    -x "*/scripts/test/*" \
    -x "*/scripts/test/" \
    -x "tools/*" \
    -x "policy/*" \
    -x ".githooks/*" \
    -x ".agystack-cloud-policy.json" \
    -x "*/.agystack-cloud-policy.json"
  printf '%s\n' "${archive}"
}

verify_archive() {
  local archive="$1"
  unzip -t "${archive}" >/dev/null
  python3 -c '
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1]) as zf:
    names = zf.namelist()
required = [
    "plugin.json",
    "README.md",
    "LICENSE",
    "agystack-models.md",
    "agystack-runtime.json.example",
    "hooks.json.example",
    "skills/statechart/scripts/statechart",
    "skills/statechart/scripts/statechart.ts",
    "skills/statechart/scripts/pipeline.ts",
]
missing = [r for r in required if r not in names]
if missing:
    raise SystemExit(f"Error: archive missing required files: {missing}")
def is_forbidden(name: str) -> bool:
    parts = name.split("/")
    return (
        name.startswith(".agents/")
        or name == ".agents"
        or name.startswith("formal/")
        or name == "formal"
        or name.startswith("tools/")
        or name == "tools"
        or name.startswith("policy/")
        or name == "policy"
        or name.startswith(".githooks/")
        or name == ".githooks"
        or name == ".agystack-cloud-policy.json"
        or name.endswith("/.agystack-cloud-policy.json")
        or name.endswith(".test.ts")
        or name.endswith(".test-helper.ts")
        or name.endswith((".pyc", ".pyo"))
        or "__pycache__" in parts
        or "node_modules" in parts
        or ".pytest_cache" in parts
        or ".ruff_cache" in parts
        or any(p.startswith(".venv") for p in parts)
        or "/scripts/test/" in f"/{name}"
        or any(parts[i : i + 2] == ["scripts", "test"] for i in range(len(parts) - 1))
    )

forbidden = [n for n in names if is_forbidden(n)]
if forbidden:
    raise SystemExit(f"Error: archive contains forbidden entries: {forbidden[:10]}")
' "${archive}"
}

if [[ "${TEST_MODE}" == "true" ]]; then
  echo "Testing package readiness for ${NAME} v${VERSION}..."
  TMP_PKG_DIR="$(mktemp -d)"
  trap 'rm -rf "${TMP_PKG_DIR}"' EXIT
  TEST_ARCHIVE="$(build_archive "${TMP_PKG_DIR}")"
  verify_archive "${TEST_ARCHIVE}"

  if command -v agy >/dev/null 2>&1; then
    agy plugin validate "${REPO_ROOT}" --strict
    echo "Package dry-run verified successfully for ${NAME} v${VERSION}"
  elif [[ "${ALLOW_MISSING_AGY}" == "true" && -n "${EXCEPTION_ID}" ]]; then
    python3 "${REPO_ROOT}/tools/guardrails/policy_exceptions.py" \
      --file "${EXCEPTIONS_FILE}" \
      --repo-root "${REPO_ROOT}" \
      --verify-id "${EXCEPTION_ID}" \
      --expected-check "package-plugin-agy-cli" \
      --expected-scope "scripts/package-plugin.sh"
    echo "Package archive dry-run verified for ${NAME} v${VERSION} (agy absent; active waiver ${EXCEPTION_ID})"
  else
    echo "Error: agy CLI not found on PATH; failing closed. Install agy or pass --allow-missing-agy --exception-id <waiver-id>." >&2
    exit 1
  fi
  exit 0
fi

DIST_DIR="${OUTPUT_DIR:-${REPO_ROOT}/dist}"
echo "Packaging ${NAME} v${VERSION} into ${DIST_DIR}/${NAME}-${VERSION}.zip..."
ARCHIVE="$(build_archive "${DIST_DIR}")"
if ! verify_archive "${ARCHIVE}"; then
  rm -f "${ARCHIVE}"
  exit 1
fi

echo "Archive created: ${ARCHIVE}"
ls -lh "${ARCHIVE}"
