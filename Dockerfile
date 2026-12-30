FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7
RUN python -m venv /opt/uv \
    && /opt/uv/bin/pip install --no-cache-dir uv==0.14.0 \
    && mkdir -p /run/iaut-zwave /var/lib/iaut/drivers/zwave \
    && chown -R 10001:10001 /run/iaut-zwave /var/lib/iaut/drivers/zwave
WORKDIR /opt/zwave
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN /opt/uv/bin/uv sync --locked --no-dev --python /usr/local/bin/python3
COPY manager.py /opt/zwave/manager.py
USER 10001:10001
ENV IAUT_DRIVER_SOCKET=/run/iaut-zwave/driver.sock
ENTRYPOINT ["/usr/local/bin/python3", "/opt/zwave/manager.py", "/opt/zwave/.venv/bin/iaut-driver-zwave"]
