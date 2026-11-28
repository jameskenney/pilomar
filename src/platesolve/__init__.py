"""Plate solving built into Pi-lomar.

Layout
------
engine/            The pilomar-platesolve add-on (MIT licence, see engine/LICENSE),
                   copied unchanged: WCS reading, solvers, centring loop, pointing
                   model, backlash, annotation. It knows nothing about Pi-lomar.
pilomar_adapter.py The only file that touches Pi-lomar's internals.
menu.py            The "Plate solve tools" menu.
web/               Optional browser interface.
gps.py             Optional GPS location and clock check.

Credits are in CREDITS.md.
"""

__version__ = "0.1.0"
