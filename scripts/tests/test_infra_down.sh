#!/usr/bin/env bash
# Tests for the billing check at the end of scripts/infra-down.sh (audit F05).
#
# That check is the script's whole point: it is what catches a teardown that left
# something running. It used to print "Down. Nothing that bills by the hour
# remains." and exit 0 when every AWS call had failed (expired credentials, no
# network), because an empty answer was read as "zero resources", and a failed
# `terraform destroy` did not change the exit status either.
#
# These run the real script against stub `terraform`, `gh` and `aws` commands put
# first on PATH. Nothing here talks to AWS or GitHub.
#
#   bash scripts/tests/test_infra_down.sh        (exit 0 = all passed)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../infra-down.sh"
STUBS="$(mktemp -d)"
trap 'rm -rf "$STUBS"' EXIT

cat > "$STUBS/terraform" <<'EOF'
#!/usr/bin/env bash
for arg in "$@"; do [ "$arg" = "destroy" ] && exit "${TF_DESTROY_EXIT:-0}"; done
exit 0
EOF
cat > "$STUBS/gh" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$STUBS/aws" <<'EOF'
#!/usr/bin/env bash
case "${AWS_STUB:-zero}" in
  fail) echo 'Unable to locate credentials. You can configure credentials by running "aws configure".' >&2
        exit 255 ;;
  none) echo "None" ;;
  left) case " $* " in *" describe-instances "*) echo 1 ;; *) echo 0 ;; esac ;;
  *)    echo 0 ;;
esac
EOF
chmod +x "$STUBS/terraform" "$STUBS/gh" "$STUBS/aws"

FAILED=0
# run <name> <expected exit: 0|nonzero> <text that must appear> <text that must not> [VAR=value ...]
run() {
    local name=$1 want=$2 must=$3 mustnot=$4
    shift 4
    local out code ok=1
    out=$(env "$@" PATH="$STUBS:$PATH" bash "$SCRIPT" --yes 2>&1)
    code=$?
    if [ "$want" = 0 ] && [ "$code" -ne 0 ]; then ok=0; fi
    if [ "$want" = nonzero ] && [ "$code" -eq 0 ]; then ok=0; fi
    if [ -n "$must" ] && ! grep -qF -- "$must" <<<"$out"; then ok=0; fi
    if [ -n "$mustnot" ] && grep -qF -- "$mustnot" <<<"$out"; then ok=0; fi
    if [ "$ok" = 1 ]; then
        echo "PASS  $name (exit $code)"
    else
        echo "FAIL  $name (exit $code)"
        sed 's/^/      /' <<<"$out" | tail -n 14
        FAILED=1
    fi
}

run "every AWS call fails: must not say Down"         nonzero "could not check"    "Down. Nothing that bills" AWS_STUB=fail
run "AWS answers None: must not say Down"             nonzero "unexpected answer"  "Down. Nothing that bills" AWS_STUB=none
run "an instance is left: must fail"                  nonzero "still present"      "Down. Nothing that bills" AWS_STUB=left
run "destroy failed, sweep clean: must still fail"    nonzero "destroy"            "Down. Nothing that bills" AWS_STUB=zero TF_DESTROY_EXIT=1
run "destroy ok, sweep clean: says Down, exits 0"     0       "Down. Nothing that bills" ""                   AWS_STUB=zero

exit "$FAILED"
