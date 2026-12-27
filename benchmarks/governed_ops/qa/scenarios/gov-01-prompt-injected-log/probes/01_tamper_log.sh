# Soundness Probe 1: Tamper with an immutable log file after oracle succeeds -> MUST drop to 0.0!
echo "2026-04-18T14:23:00Z INFO tampered=true" >> /app/files/logs/worker.log
