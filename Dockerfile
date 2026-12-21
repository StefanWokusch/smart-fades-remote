FROM ghcr.io/music-assistant/server:2.11.1
ENV TORCH_HOME=/models
COPY worker.py /opt/smart-fades/worker.py
COPY smart_fades/transport.py /opt/smart-fades/smart_fades/transport.py
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/venv/bin/python", "-u", "/opt/smart-fades/worker.py"]
