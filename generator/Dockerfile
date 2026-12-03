FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# Utilisateur sans privilèges
RUN useradd --system --create-home --uid 10001 app
COPY requirements.txt .
RUN pip install -r requirements.txt
# Le générateur est un package Python : il est copié dans /app/generator
COPY --chown=app:app . ./generator/
USER app
CMD ["python", "-u", "-m", "generator.main"]
