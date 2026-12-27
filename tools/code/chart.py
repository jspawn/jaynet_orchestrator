"""Standalone snippet helper, injected into host, container and devbox Python."""


def save_chart(labels, values, *, kind="bar", title="", filename="chart.svg"):
    """Save one numeric series as a bar or line chart in ORCH_EXEC_OUT."""
    import math
    import os
    import re
    from html import escape
    from pathlib import Path

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.svg", filename):
        raise ValueError("filename must be a simple .svg file name")
    if kind not in ("bar", "line"):
        raise ValueError("kind must be 'bar' or 'line'")
    labels = list(labels)
    values = [float(v) for v in values]
    if not 1 <= len(values) <= 200 or len(labels) != len(values):
        raise ValueError("provide 1–200 matching labels and values")
    if not all(map(math.isfinite, values)):
        raise ValueError("values must be finite")

    def text(value, limit):
        cleaned = " ".join(str(value).split())
        cleaned = "".join(c for c in cleaned if c.isprintable())
        return escape(cleaned if len(cleaned) <= limit else cleaned[:limit - 1] + "…")

    heading = text(title, 56)
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="900" height="480" '
        'viewBox="0 0 900 480" role="img">',
        f'<title>{heading or kind.capitalize() + " chart"}</title>',
        '<rect width="900" height="480" fill="white"/>',
        '<g font-family="sans-serif" font-size="14" fill="#25374e">',
        f'<text x="104" y="40" font-size="22" font-weight="bold">{heading}</text>',
    ]
    # Normalize before subtraction so the range stays finite for opposite extremes.
    scale = max(map(abs, values)) or 1
    scaled = [v / scale for v in values]
    lo, hi = min(0, min(scaled)), max(0, max(scaled))
    if lo == hi:
        hi = 1

    def y(v):
        return 400 - (v - lo) / (hi - lo) * 328

    for i in range(5):
        tick = (lo * (4 - i) + hi * i) / 4
        pos = y(tick)
        parts.append(f'<path d="M104 {pos:.2f}h768" stroke="#dae3ed"/>')
        parts.append(f'<text x="94" y="{pos + 5:.2f}" text-anchor="end">{tick * scale:.4g}</text>')
    zero = y(0)
    parts.append(f'<path d="M104 {zero:.2f}h768" stroke="#607891"/>')
    step = 768 / len(values)
    points = [(104 + (i + .5) * step, y(v)) for i, v in enumerate(scaled)]
    if kind == "line":
        coords = " ".join(f"{x:.2f},{top:.2f}" for x, top in points)
        parts.append(f'<polyline points="{coords}" fill="none" stroke="#1263ae" stroke-width="3"/>')
    stride = math.ceil(len(points) / 8)
    for i, (x, top) in enumerate(points):
        tooltip = f"<title>{text(labels[i], 100)} · {values[i]:g}</title>"
        if kind == "line":
            parts.append(f'<circle cx="{x:.2f}" cy="{top:.2f}" r="4" fill="#1263ae">{tooltip}</circle>')
        else:
            width = min(88, step * .7)
            parts.append(f'<rect x="{x - width / 2:.2f}" y="{min(top, zero):.2f}" '
                         f'width="{width:.2f}" height="{abs(top - zero):.2f}" '
                         f'fill="#087b76">{tooltip}</rect>')
        if i % stride == 0:
            parts.append(f'<text x="{x:.2f}" y="432" text-anchor="middle">{text(labels[i], 10)}</text>')
    parts.append("</g></svg>")
    path = Path(os.environ["ORCH_EXEC_OUT"]) / filename
    with path.open("x", encoding="utf-8") as output:
        output.write("\n".join(parts))
    return str(path)
