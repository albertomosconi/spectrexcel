"""Explicit series colours matching what Excel shows for chart style 5.

Without an explicit colour a series line is "automatic" in Excel, and recolouring
it there resets the custom line width to the style default. Writing the colour
keeps the width when users restyle the chart.
"""

# Accent 3 of the Office theme that XlsxWriter embeds in every workbook.
STYLE_5_ACCENT = (0x9B, 0xBB, 0x59)


def _to_linear(channel: int) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _to_srgb(value: float) -> int:
    value = min(max(value, 0.0), 1.0)
    value = value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055
    return round(value * 255)


def series_colors(count: int) -> list[str]:
    """Return '#RRGGBB' colours for `count` series, darkest first.

    Style 5 shades the accent colour per series: offsets are evenly spaced
    across -70% (shade) to +70% (tint), excluding both ends, and applied to
    linear RGB.
    """
    colors = []
    for index in range(count):
        offset = (index + 1) / (count + 1) * 1.4 - 0.7
        channels = []
        for channel in STYLE_5_ACCENT:
            linear = _to_linear(channel)
            if offset < 0:
                linear *= 1 + offset
            else:
                linear = 1 - (1 - linear) * (1 - offset)
            channels.append(_to_srgb(linear))
        colors.append("#{:02X}{:02X}{:02X}".format(*channels))
    return colors
