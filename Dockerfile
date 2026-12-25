FROM ghcr.io/music-assistant/server:2.11.1
ENV TORCH_HOME=/models
ENV HF_HOME=/models/huggingface HF_HUB_DISABLE_XET=1 HF_HUB_DISABLE_PROGRESS_BARS=1
COPY worker.py beat_analyzer.py /opt/smart-fades/
COPY smart_fades/transport.py /opt/smart-fades/smart_fades/transport.py
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/venv/bin/python", "-u", "/opt/smart-fades/worker.py"]
