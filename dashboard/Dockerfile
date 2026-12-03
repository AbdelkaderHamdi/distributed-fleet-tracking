# Contexte de build : racine du dépôt (le dashboard réutilise queries/ et les tracés du générateur)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN useradd --system --create-home --uid 10001 app
COPY dashboard/requirements.txt dashboard/requirements.txt
RUN pip install -r dashboard/requirements.txt
COPY --chown=app:app dashboard/ dashboard/
COPY --chown=app:app queries/ queries/
COPY --chown=app:app generator/__init__.py generator/routes.py generator/
COPY --chown=app:app generator/data/routes_osrm.json generator/data/routes_osrm.json
USER app
EXPOSE 8501
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8501/_stcore/health')"
CMD ["streamlit", "run", "dashboard/app.py", "--server.port=8501", "--server.address=0.0.0.0", \
     "--server.headless=true", "--browser.gatherUsageStats=false"]
