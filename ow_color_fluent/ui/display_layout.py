"""Monitor and game-window placement in physical pixels."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math

MIN_WIDTH = 250
MIN_HEIGHT = 142


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int

    def capture_region(self) -> dict[str, int]:
        return dict(left=self.x, top=self.y, width=self.width, height=self.height)

    def overlap(self, other: Rect) -> Rect:
        left = max(self.x, other.x)
        top = max(self.y, other.y)
        right = min(self.x + self.width, other.x + other.width)
        bottom = min(self.y + self.height, other.y + other.height)
        return Rect(left, top, max(0, right - left), max(0, bottom - top))

    @property
    def area(self) -> int:
        return self.width * self.height


@dataclass(frozen=True)
class Display:
    device: str
    bounds: Rect
    primary: bool = False


def display_at(displays: list[Display], x: int, y: int) -> Display:
    def distance(display: Display) -> int:
        r = display.bounds
        dx = max(r.x - x, x - (r.x + r.width - 1), 0)
        dy = max(r.y - y, y - (r.y + r.height - 1), 0)
        return dx * dx + dy * dy

    return min(displays, key=distance)


def fit(rect: Rect, bounds: Rect) -> Rect:
    width = min(bounds.width, max(MIN_WIDTH, rect.width))
    height = min(bounds.height, max(MIN_HEIGHT, rect.height))
    x = max(bounds.x, min(rect.x, bounds.x + bounds.width - width))
    y = max(bounds.y, min(rect.y, bounds.y + bounds.height - height))
    return Rect(x, y, width, height)


def default_region(bounds: Rect) -> Rect:
    reference_width = min(bounds.width, bounds.height * 16 / 9)
    margin = max(12, round(bounds.height * 0.025))
    height = round(bounds.height * 0.23)
    return fit(
        Rect(bounds.x + margin, bounds.y + bounds.height - height - 2 * margin,
             round(reference_width * 0.35), height),
        bounds,
    )


def relative_region(rect: Rect, bounds: Rect) -> list[float]:
    return [
        (rect.x - bounds.x) / bounds.width,
        (rect.y - bounds.y) / bounds.height,
        rect.width / bounds.width,
        rect.height / bounds.height,
    ]


def restore_region(saved: object, bounds: Rect) -> Rect:
    if (
        isinstance(saved, list)
        and len(saved) == 4
        and all(type(v) in (int, float) and 0 <= v <= 1 for v in saved)
        and saved[2] > 0 and saved[3] > 0
    ):
        x, y, w, h = saved
        return fit(
            Rect(bounds.x + round(x * bounds.width), bounds.y + round(y * bounds.height),
                 round(w * bounds.width), round(h * bounds.height)),
            bounds,
        )
    return default_region(bounds)


def aspect_profile(bounds: Rect) -> str:
    major, minor = max(bounds.width, bounds.height), min(bounds.width, bounds.height)
    ratio = major / minor
    # 2560×1080 and 3440×1440 belong to the same ultrawide family.
    common = [(5, 4), (4, 3), (3, 2), (16, 10), (16, 9), (21, 9), (32, 9)]
    width, height = min(common, key=lambda pair: abs(ratio / (pair[0] / pair[1]) - 1))
    if abs(ratio / (width / height) - 1) > 0.03:
        closest = Fraction(major, minor).limit_denominator(12)
        width, height = closest.numerator, closest.denominator
    return f"{width}:{height}" if bounds.width >= bounds.height else f"{height}:{width}"


def covered_by_displays(region: Rect, displays: list[Display]) -> bool:
    """Check the crop against the union of visible monitor rectangles, including seams."""
    if not region.area:
        return False
    visible = [region.overlap(display.bounds) for display in displays]
    visible = [part for part in visible if part.area]
    y_edges = sorted({region.y, region.y + region.height} |
                     {edge for part in visible for edge in (part.y, part.y + part.height)})
    for top, bottom in zip(y_edges, y_edges[1:]):
        covered_to = region.x
        for part in sorted(visible, key=lambda part: part.x):
            if part.y <= top and part.y + part.height >= bottom and part.x <= covered_to:
                covered_to = max(covered_to, part.x + part.width)
        if covered_to < region.x + region.width:
            return False
    return True


def fit_game_region(region: Rect, game: Rect, displays: list[Display]) -> Rect | None:
    if game.width < MIN_WIDTH or game.height < MIN_HEIGHT:
        return None
    desired = fit(region, game)
    if covered_by_displays(desired, displays):
        return desired
    visible = [game.overlap(display.bounds) for display in displays]
    usable = [part for part in visible if part.width >= MIN_WIDTH and part.height >= MIN_HEIGHT]
    target = max(usable, key=lambda part: (part.overlap(desired).area, part.area), default=None)
    return fit(desired, target) if target else None


def hud_scale(rect: Rect, display_height: int, dpi: int) -> float:
    preferred = max(dpi / 96, math.sqrt(display_height / 1080))
    # Fit the setup controls within a small selection even on a 200% display.
    return max(0.65, min(preferred, rect.width / 350, rect.height / 180))
