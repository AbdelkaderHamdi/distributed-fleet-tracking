"""Configuration de la journalisation (stdout, horodatage UTC).

Appelée au démarrage du processus principal ET de chaque worker : avec le mode
« spawn » de multiprocessing, un processus fils ne hérite pas de la configuration.
"""

import logging
import sys
import time

_MARK = "_fleet_handler"


def setup_logging(level="INFO"):
    root = logging.getLogger()
    if not any(getattr(h, _MARK, False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s",
                                      "%Y-%m-%dT%H:%M:%S")
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        setattr(handler, _MARK, True)
        root.addHandler(handler)
    root.setLevel(level)
