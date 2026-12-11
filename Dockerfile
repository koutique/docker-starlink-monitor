FROM rust:1.90-bookworm AS dish-build
RUN apt-get update \
    && apt-get install -y --no-install-recommends protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY dish-client/ ./
RUN cargo build --locked --release

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=dish-build /build/target/release/starlink-dish /usr/local/bin/starlink-dish
COPY server.py LICENSE ./
COPY dish-client/LICENSE ./LICENSE.starlink-dish
COPY static/ ./static/
USER 65532:65532
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--worker-tmp-dir", "/dev/shm", "server:application"]
