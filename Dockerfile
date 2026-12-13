# Python 3.12 on Debian
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies for OpenCV and python-magic, curl for the
# health check, and a compiler for psutil, which has no wheel for Python 3.12
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gcc \
    libc6-dev \
    libgl1 \
    libglib2.0-0 \
    libmagic1 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user for security
# (1000 is the first user of most Linux hosts, so the mounted folders are writable)
RUN groupadd -g 1000 appuser && useradd -u 1000 -g appuser appuser

# Copy requirements first for better caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Create necessary directories and set permissions
RUN mkdir -p uploads processed logs && \
    chown -R appuser:appuser /app

# Switch to non-root user
USER appuser

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# One worker only: the queue and the progress of the tasks live in its memory
ENV HOST=0.0.0.0 PORT=8000
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 100 --bind \"$HOST:$PORT\" app:app"]
