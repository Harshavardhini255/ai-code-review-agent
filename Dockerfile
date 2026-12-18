# Small image for the aicr CLI.
# Build:  docker build -t aicr .
# Run:    docker run --rm -e AICR_API_KEY=... -v "$PWD:/work" -w /work aicr review app.py
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN python -m pip install --no-cache-dir .

# Drop to a non-root user; mount the repo you want reviewed at /work.
RUN useradd --create-home --uid 10001 aicr
USER aicr

WORKDIR /work

ENTRYPOINT ["aicr"]

# Web deployments (Render, Fly, etc.) can run the image with no extra command.
# CLI users can still override it, e.g. `docker run ... aicr review app.py`.
CMD ["serve", "--host", "0.0.0.0", "--port", "10000"]
