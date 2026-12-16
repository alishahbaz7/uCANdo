"""Is this a bus worth recording? Ten seconds of listening, and an answer in words.

Every case below cost someone an afternoon: a port behind a gateway looks exactly like a broken
cable, and a bus on which nobody acknowledges looks like a busy one.
"""

from __future__ import annotations

from .check import DIAGNOSTIC, Key

SECONDS = 8.0
#: Tried in the order they are met on cars and trucks.
BITRATES = (500_000, 250_000, 125_000, 1_000_000, 100_000, 50_000)


def judge(*, seconds: float, counts: dict[Key, int], errors: int = 0, read_error: str = "", listen_only: bool = True,
          bitrate: int = 500_000) -> dict:
    """→ {verdict, level, text, do, fps, ids, frames, errors}"""
    frames = sum(counts.values())
    fps = frames / seconds if seconds else 0.0
    own = [k for k in counts if not (k[0] in DIAGNOSTIC and not k[1])]
    base = {"fps": round(fps), "ids": len(counts), "frames": frames, "errors": errors, "bitrate": bitrate,
            "listen_only": listen_only}

    def say(verdict, level, text, do=""):
        return {**base, "verdict": verdict, "level": level, "text": text, "do": do}

    if read_error:
        return say("Adapter lost", "bad", f"The adapter stopped answering: {read_error}", "Plug it in again and connect")
    if not frames and errors > 5:
        return say("Wrong bitrate", "bad", f"There is traffic, but none of it can be read at {bitrate // 1000} kbit/s",
                   "Find the bitrate, or choose another")
    if not frames:
        return say("No traffic", "warn", "Nothing was sent in the whole check",
                   "Switch the ignition on. If it stays silent, the port is behind a gateway or the cable is not on a bus")
    if not own:
        return say("Only a scan tool", "warn", "The only traffic is a tool asking the car. The car itself sends nothing here",
                   "This port is behind a gateway: connect to a bus behind it, or allow requests")
    top = max(counts.values())
    if len(counts) <= 3 and fps > 300 and top / seconds > 300:
        return say("Nobody acknowledges", "bad", "One frame is sent again and again, because nothing on this bus confirms it",
                   "Connect the car's own unit through a Y-cable, or connect without listen-only")
    if errors > max(20, frames * 0.02):
        return say("Many errors", "warn", f"{errors} errors in {seconds:.0f} seconds",
                   "Check the wires, the ground and that the bus has its two 120 ohm resistors")
    if len(own) < 5:
        return say("Very little traffic", "warn", f"Only {len(own)} IDs. The car may be asleep or waking up",
                   "Switch the ignition on and check again")
    return say("Healthy", "ok", f"{len(counts)} IDs, " + f"{fps:,.0f}".replace(",", " ") + " frames a second")


def best_bitrate(results: list[dict]) -> int | None:
    """*results*: {bitrate, frames, errors} of each try. The one that was read, clearly."""
    good = [r for r in results if r["frames"] >= 10 and r["errors"] <= r["frames"] * 0.05]
    return max(good, key=lambda r: r["frames"])["bitrate"] if good else None
