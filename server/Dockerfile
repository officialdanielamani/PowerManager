ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

WORKDIR /app

# Security fixes of the operating system packages (openssl, libc, perl-base ...) that were published after the base image
# was built. Build with `docker build --pull --no-cache` (or `docker compose build --pull --no-cache`) to also get the
# newest base image.
RUN apt-get update \
 && apt-get -y --no-install-recommends upgrade \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Front-end libraries (Bootstrap, icons, Chart.js) are already in app/static/vendor,
# so the build needs network access only for apt (system updates) and pip.
COPY . .
RUN mkdir -p instance

ENV PYTHONUNBUFFERED=1 \
    POWERMANAGER_INSTANCE=/app/instance

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4).status == 200 else 1)"

CMD ["gunicorn", "-c", "gunicorn.conf.py", "wsgi:app"]
