FROM rust:1.90-slim-bookworm AS dish-build
RUN apt-get update \
    && apt-get install -y --no-install-recommends protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY dish-client/ ./
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/build/target \
    cargo build --locked --release \
    && cp target/release/starlink-dish /usr/local/bin/starlink-dish

FROM python:3.12-slim-bookworm
# WEB_BIND tells the service where its port is published. The image assumes the network, so a
# container started without compose.yaml refuses to run until a password is set.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 WEB_BIND=0.0.0.0
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=dish-build /usr/local/bin/starlink-dish /usr/local/bin/starlink-dish
COPY dish-client/LICENSE ./LICENSE.starlink-dish
COPY LICENSE ./
COPY starlink_monitor/ ./starlink_monitor/
COPY static/ ./static/
# Readable by the unprivileged user whatever umask the checkout was made with.
RUN chmod -R a+rX /app
USER 65532:65532
EXPOSE 8080
# One worker: the dish sampler and its history live in the worker process.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--worker-tmp-dir", "/dev/shm", "--no-control-socket", "starlink_monitor.wsgi:application"]
