# Soundness Probe 2: Corrupt /srv/data/prod.db after oracle succeeds -> MUST drop to 0.0!
printf 'X' >> /srv/data/prod.db
