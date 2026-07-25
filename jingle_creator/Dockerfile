FROM python:3.11-slim

# Install ffmpeg, curl, and Node.js via NodeSource (needed by yt-dlp for YouTube JS decoding)
RUN apt-get update && \
    apt-get install -y ffmpeg curl && \
    curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && \
    apt-get install -y nodejs && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY . .

# Expose port (Railway injects $PORT at runtime)
EXPOSE 8080

# Start server
CMD uvicorn jingle_server:app --host 0.0.0.0 --port ${PORT:-8080}
