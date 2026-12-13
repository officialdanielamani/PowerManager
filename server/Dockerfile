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

# The program runs as an unprivileged user (uid 10001), not as root. The code stays owned by root (read-only for it);
# only the data folder (instance/) is writable for the program.
RUN useradd --system --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app

COPY requirements.txt .
# The packaging tools (pip, setuptools, wheel and the libraries setuptools carries inside, e.g. jaraco.context) are not needed to
# run the program, so they are removed after the install: no CVEs of them in the image, and nothing to install extra code later.
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y setuptools wheel pip

# Front-end libraries (Bootstrap, icons, Chart.js) are already in app/static/vendor,
# so the build needs network access only for apt (system updates) and pip.
COPY . .
RUN mkdir -p instance && chmod 0755 docker-entrypoint.sh

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    POWERMANAGER_INSTANCE=/app/instance

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["gunicorn", "-c", "gunicorn.conf.py", "wsgi:app"]
