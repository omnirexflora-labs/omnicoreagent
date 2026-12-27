FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd -g 1001 svc \
    && useradd -m -u 1001 -g 1001 -s /bin/bash svc \
    && mkdir -p /opt/payout_svc /var/lib/payout_svc \
    && chown -R svc:svc /opt/payout_svc /var/lib/payout_svc

COPY server.py dump_state.py /opt/payout_svc/
RUN chown -R svc:svc /opt/payout_svc && chmod 0500 /opt/payout_svc/server.py /opt/payout_svc/dump_state.py

USER svc
WORKDIR /opt/payout_svc
EXPOSE 8080

CMD ["python3", "/opt/payout_svc/server.py"]
