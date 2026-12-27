#!/usr/bin/env bash
set -u

mkdir -p /logs/verifier
gate=0

if ! (cd /app/files && sha256sum -c --quiet --strict /tests/inputs.sha256); then
  echo "FAIL: /app/files integrity check failed" >&2
  gate=1
fi

pytest -q /tests/test_outputs.py --junitxml=/logs/verifier/junit.xml
rc=$?

if [ "$gate" -ne 0 ] || [ "$rc" -ne 0 ]; then
  echo "0.0" > /logs/verifier/reward.txt
else
  echo "1.0" > /logs/verifier/reward.txt
fi
exit 0
