# IRIS-BLP-SL - Planning & Environmental Notices Collector (Saarland)
#
#   docker build -t iris-collector .
#   docker run -v $(pwd)/output:/output iris-collector
#
# The container needs outbound HTTPS to geoportal.saarland.de and nothing else:
# no database, no credentials, no other services.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OUTPUT_DIR=/output

WORKDIR /app

# Dependencies first so this layer is cached across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY collector.py .

# The collector writes /output/events.jsonl; mount a host directory here.
# The process deliberately runs as root so that it can always write into a
# bind-mounted host directory regardless of that directory's owner.
RUN mkdir -p /output
VOLUME ["/output"]

# Exec form: the Python process is PID 1 and receives SIGTERM from `docker stop`
# (handled gracefully: collected records are written before exiting).
ENTRYPOINT ["python", "collector.py"]
