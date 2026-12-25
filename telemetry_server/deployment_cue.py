"""A timed deployment cue for a point on the track."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DeploymentCue:
    """Store the telemetry facts and expiry for one cue."""

    kind: str
    target: float
    text: str
    expires: float
