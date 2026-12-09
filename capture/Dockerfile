# Headless Chromium for the README screenshots and the demo GIF only. It runs on demand
# (compose profile "media"), talks only to the `web` service and is never published.
FROM mcr.microsoft.com/playwright/python:v1.57.0-noble@sha256:3de745b23fc4b33fccbcb3f592ee52dd5c80ce79f19f839c825ce23364e403c1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
# Exact pin (not hash-locked, not covered by pip-audit - see SECURITY.md "Known gaps").
RUN pip install --no-cache-dir playwright==1.57.0
WORKDIR /srv
COPY capture.py cover.html ./
COPY fonts ./fonts
USER pwuser
CMD ["python", "capture.py", "--help"]
