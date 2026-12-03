FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    DENO_INSTALL=/usr/local \
    HOME=/home/user \
    HF_HOME=/home/user/.cache/huggingface

WORKDIR /app

# FFmpeg مطلوب لـ yt-dlp وتحويل ملفات الترجمة والصوت.
# curl + unzip مطلوبان لتثبيت Deno.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        curl \
        unzip \
    && rm -rf /var/lib/apt/lists/*

# Deno هو JavaScript runtime المستخدم بواسطة yt-dlp مع YouTube.
# نثبت إصداراً محدداً لضمان ثبات الـ build.
RUN curl -fsSL https://deno.land/install.sh | sh -s v2.9.5 \
    && deno --version

COPY requirements.txt requirements-opus.txt /app/

# تثبيت اعتماديات Python أثناء مرحلة البناء بصلاحيات root.
RUN python -m pip install --upgrade pip \
    && python -m pip install -r /app/requirements.txt

# إنشاء مستخدم تشغيل غير root بمعرّف 1000،
# وتجهيز مجلدات قابلة للكتابة لـ Whisper وArgos والكاش والملفات المؤقتة.
RUN useradd --create-home --uid 1000 --shell /bin/bash user \
    && mkdir -p \
        /app/temp \
        /home/user/.cache/huggingface \
        /home/user/.local/share \
    && chown -R user:user \
        /app \
        /home/user

COPY --chown=user:user . /app

USER user

EXPOSE 8080

CMD ["python", "app.py"]
