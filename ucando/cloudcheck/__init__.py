"""Cloud check: is what the device reported to the cloud what was on the bus?

``rawlog``  the platform's raw-log export -> packets and their raw CAN frames
``check``   packets + a signal definition + reference CAN logs -> findings, values, differences
``excel``   the same as a workbook

Pure modules: no bus, no server state. ``server.py`` holds one :class:`check.CloudCheck`.
"""

from .check import CloudCheck
from .rawlog import is_raw_log, read

__all__ = ["CloudCheck", "is_raw_log", "read"]
