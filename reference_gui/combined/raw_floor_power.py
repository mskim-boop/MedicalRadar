"""Five seconds of changing raw floor power while the monitored bed is empty."""
from math import isfinite, log10
from below_floor_fall import EmptyFloorPowerFall


class RawFloorPowerFall:
    def __init__(self):
        self.motion = EmptyFloorPowerFall()

    def observe(self, frame, power, updated, vacant):
        db = 10 * log10(1 + power) if updated and power is not None and isfinite(power) and power >= 0 else None
        event = self.motion.update(frame, db, enabled=vacant, existing_event=False)
        if event is not None:
            event.update(method="raw_floor_power", confirmation="raw_floor_motion",
                         raw_spread_db=event.pop("residual_spread_db"), raw_limit_db=event.pop("residual_limit_db"))
        return event
