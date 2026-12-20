FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates util-linux && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PORT=3000
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py music_sources.py music_check.py personality.py permissions.py identity.py state_store.py ./
COPY movie_game.py room_social.py offline_chat.py offline_seed.txt trivia.py ./
COPY wardrobe.py ./
COPY movement.py ./
COPY telegram_bridge.py ./
COPY discord_bridge.py discord_community.py ./
COPY discord_ops.py ./
COPY room_moderation.py ./
COPY room_control.py ./
COPY room_language.py room_settings.py private_invites.py telegram_controls.py ramsei_web.py ramsei_web.css ramzy_locale.py ./
COPY ramzy_share.png.b64 ./
COPY local_control.py botctl.py ./
COPY migrate_database.py ./
RUN useradd --create-home bot && mkdir -p /app/data && chown -R bot:bot /app
COPY entrypoint.sh /usr/local/bin/ramsei-entrypoint
RUN sed -i 's/\r$//' /usr/local/bin/ramsei-entrypoint && chmod 755 /usr/local/bin/ramsei-entrypoint
ENTRYPOINT ["/usr/local/bin/ramsei-entrypoint"]
EXPOSE 3000
CMD ["python", "bot.py"]


