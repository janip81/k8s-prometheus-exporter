FROM python:3.12-alpine

# Install build dependencies for some Python packages
RUN apk add --no-cache \
    gcc \
    musl-dev \
    linux-headers

# Set working directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt && \
    apk del gcc musl-dev linux-headers

# Copy application code
COPY src/ ./src/

# Create exporters directory
RUN mkdir -p /exporters

# Set environment variables with defaults
ENV EXPORTERS_DIR=/exporters \
    METRICS_PORT=9100 \
    LOG_LEVEL=INFO \
    RELOAD_DEBOUNCE=5 \
    PYTHONUNBUFFERED=1

# Expose metrics port
EXPOSE 9100

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD wget --no-verbose --tries=1 --spider http://localhost:9100/health || exit 1

# Run as non-root user
RUN adduser -D -u 1000 exporter
USER exporter

# Entry point
ENTRYPOINT ["python", "-m", "src.main"]
