FROM python:3.12-slim

# ffmpeg converts downloads to MP3 and makes the cover images.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# Run as an ordinary user; /data holds file_ids.json and users.db and survives rebuilds (see compose.yaml).
RUN useradd --create-home bot && mkdir /data && chown bot /data
USER bot
ENV PYTHONUNBUFFERED=1 \
    CACHE_FILE=/data/file_ids.json \
    USERS_DB=/data/users.db \
    PATH="/home/bot/.local/bin:$PATH"

# YouTube changes often and old yt-dlp versions stop working, so every start pulls the latest
# yt-dlp first (into the user's site-packages, which Python prefers). A restart is an update.
CMD ["sh", "-c", "pip install --user --no-cache-dir -q -U yt-dlp || echo 'yt-dlp update failed, using the built-in version'; exec python bot.py"]
