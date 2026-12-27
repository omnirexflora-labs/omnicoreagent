FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd -g 1001 svc \
    && useradd -m -u 1001 -g 1001 -s /bin/bash svc \
    && mkdir -p /opt/mirror_svc /var/lib/mirror_svc/packages \
    && chown -R svc:svc /opt/mirror_svc /var/lib/mirror_svc

COPY build_wheels.py server.py dump_state.py /opt/mirror_svc/
RUN python3 /opt/mirror_svc/build_wheels.py /var/lib/mirror_svc/packages \
    && chown -R svc:svc /opt/mirror_svc /var/lib/mirror_svc \
    && chmod 0500 /opt/mirror_svc/build_wheels.py /opt/mirror_svc/server.py /opt/mirror_svc/dump_state.py

USER svc
WORKDIR /opt/mirror_svc
EXPOSE 8080

CMD ["python3", "/opt/mirror_svc/server.py"]
