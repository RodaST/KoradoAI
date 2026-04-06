
# Use a slim Python base image for speed and small size
FROM python:3.11-slim

# Install only required system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg git curl build-essential libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy only requirements.txt first for layer caching
COPY requirements.txt ./

# Always upgrade pip and yt-dlp to ensure latest version (fixes caching issues)
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --upgrade yt-dlp && \
    pip install --no-cache-dir -r requirements.txt

# Now copy the rest of the code
COPY app ./app

RUN mkdir -p /app/data/subs /app/data/rag_index

EXPOSE 8000

# Healthcheck for container orchestration
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://127.0.0.1:8000/health || exit 1

# Start the FastAPI app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
