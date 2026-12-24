"""Annual averages, moving averages, attainment and multi-decade trends."""

from .analytics import (
    compute_annual_averages,
    compute_long_term_trends,
    compute_moving_averages,
    interpolated_attainment,
    summarize_annual_averages,
)

__all__ = [
    "compute_annual_averages",
    "compute_long_term_trends",
    "compute_moving_averages",
    "interpolated_attainment",
    "summarize_annual_averages",
]
