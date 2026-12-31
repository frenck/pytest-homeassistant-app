"""A Supervisor and Home Assistant that are simulated, and ready in seconds.

`supervisor.py` runs in pytest, and starts `server.py` in a container.
"""

from .supervisor import SimulatedSupervisor, check_config

__all__ = ["SimulatedSupervisor", "check_config"]
