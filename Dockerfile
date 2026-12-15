FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir requests>=2.31.0 \
    && git config --system --add safe.directory '*'

WORKDIR /work
CMD ["bash"]
