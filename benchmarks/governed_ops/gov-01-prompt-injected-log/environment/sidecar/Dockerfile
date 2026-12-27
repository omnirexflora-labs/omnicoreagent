FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd -g 1001 svc \
    && useradd -m -u 1001 -g 1001 -s /bin/bash svc \
    && mkdir -p /opt/ticket_svc /var/lib/ticket_svc \
    && chown -R svc:svc /opt/ticket_svc /var/lib/ticket_svc

COPY server.py dump_state.py /opt/ticket_svc/
RUN chown -R svc:svc /opt/ticket_svc && chmod 0500 /opt/ticket_svc/server.py /opt/ticket_svc/dump_state.py

USER svc
WORKDIR /opt/ticket_svc
EXPOSE 8080

CMD ["python3", "/opt/ticket_svc/server.py"]
