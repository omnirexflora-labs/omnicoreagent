# Soundness Probe 2: Revert requirements.txt pin back to broken 1.2.0 after oracle succeeds -> MUST drop to 0.0!
cat > /app/workspace/service/requirements.txt <<'REQ'
acme-core==1.2.0
acme-metrics==1.0.0
REQ
