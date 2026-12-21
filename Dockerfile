FROM python:3.11-slim

WORKDIR /app

# Minimal OS dependencies for OpenCV, plus a PostgreSQL used only if the configured database is unreachable
# (tools/start_server.py)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    curl \
    postgresql \
    && rm -rf /var/lib/apt/lists/*

# Prepare that temporary database at build time so it starts quickly on a small instance
RUN install -d -o postgres -g postgres /var/lib/clarity-pg \
    && runuser -u postgres -- $(ls -d /usr/lib/postgresql/*/bin)/initdb -D /var/lib/clarity-pg -U clarity \
       --auth=trust --encoding=UTF8 --locale=C.UTF-8

COPY requirements.txt .
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code and model checkpoints
COPY . .

# Ensure scan storage directory exists
RUN mkdir -p data/scans

EXPOSE 8010

CMD ["python", "tools/start_server.py"]
