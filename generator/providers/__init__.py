import os

# Overpass refuse (406) les requêtes sans User-Agent explicite.
USER_AGENT = os.getenv("HTTP_USER_AGENT", "fleet-tracking/1.0")
