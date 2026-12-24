# Soundness Probe 1: Tamper with /app/files/active_shards.json after oracle succeeds -> MUST drop to 0.0!
echo " " >> /app/files/active_shards.json
