"""Vista isométrica del brazo articulado y la célula de agarre."""

import math

from fanuc import FanucSimulator, LINKS, SHOULDER_HEIGHT


PITCH = 23
BOX_HEIGHT = 13
TOOL_DEPTH = 12


def station(column, row):
    return (column - 3.5) * PITCH, 55 + row * PITCH


def arm_points(tcp):
    """Resuelve hombro y codo en el plano radial y mantiene vertical la herramienta."""
    x, y, z = tcp
    radius = math.hypot(x, y)
    wrist_z = z + TOOL_DEPTH
    rise = wrist_z - SHOULDER_HEIGHT
    first, second, _ = LINKS
    distance = math.hypot(radius, rise)
    cosine = (first ** 2 + distance ** 2 - second ** 2) / (2 * first * distance)
    shoulder = math.atan2(rise, radius) + math.acos(max(-1, min(1, cosine)))
    elbow_radius = first * math.cos(shoulder)
    elbow = (x * elbow_radius / radius, y * elbow_radius / radius,
             SHOULDER_HEIGHT + first * math.sin(shoulder))
    return ((0, 0, 8), (0, 0, SHOULDER_HEIGHT), elbow, (x, y, wrist_z))


def draw_scene(canvas, tcp, boxes, carried, vacuum):
    canvas.delete("all")
    width, height = canvas.winfo_width(), canvas.winfo_height()
    if width < 50 or height < 50:
        return
    scale = min((width - 20) / 285, (height - 35) / 240)

    def project(point):
        x, y = FanucSimulator.projection(0, point)
        return width * .59 + x * scale, height * .58 + y * scale

    def polygon(points, fill, outline):
        coordinates = [value for point in points for value in project(point)]
        canvas.create_polygon(*coordinates, fill=fill, outline=outline)

    def prism(x, y, z, dx, dy, dz, colors, outline):
        a, b, c, d = ((x - dx, y - dy), (x + dx, y - dy),
                      (x + dx, y + dy), (x - dx, y + dy))
        for p, q, color in ((b, c, colors[1]), (c, d, colors[2])):
            polygon(((*p, z), (*q, z), (*q, z + dz), (*p, z + dz)), color, outline)
        polygon(tuple((*p, z + dz) for p in (a, b, c, d)), colors[0], outline)

    canvas.create_text(12, 10, anchor="nw", text="Vista 3D · Robot articulado",
                       font=("Segoe UI", 11, "bold"), fill="#203847")
    polygon(((-108, -25, -6), (108, -25, -6), (108, 145, -6), (-108, 145, -6)),
            "#dce6ea", "#a6b9c3")
    for column, color in ((.5, "#708c9a"), (3.5, "#ba9a68"), (6.5, "#708c9a")):
        x, y = station(column, 1.5)
        prism(x, y, -6, PITCH, 2 * PITCH, 6, (color, "#647985", "#556974"), "#4f6572")
        for row in range(4):
            _, yy = station(column, row - .5)
            canvas.create_line(*project((x - PITCH, yy, 0)), *project((x + PITCH, yy, 0)),
                               fill="#d3e1e7")

    carton = ("#edb46f", "#c88441", "#a96432")
    for (column, row), count in sorted(boxes.items(), key=lambda item: sum(item[0])):
        x, y = station(column, row)
        for level in range(count):
            prism(x, y, level * BOX_HEIGHT, 9, 9, BOX_HEIGHT, carton, "#7f4b29")

    prism(0, 0, -6, 19, 19, 14, ("#546675", "#40515d", "#334551"), "#243944")
    points = [project(point) for point in arm_points(tcp)]
    for a, b in zip(points, points[1:]):
        canvas.create_line(*a, *b, width=max(5, 23 * scale), fill="#283c47", capstyle="round")
        canvas.create_line(*a, *b, width=max(4, 18 * scale), fill="#f4be32", capstyle="round")
    for x, y in points[1:]:
        radius = max(3, 7 * scale)
        canvas.create_oval(x-radius, y-radius, x+radius, y+radius, fill="#546675", outline="#243944", width=2)

    x, y, z = tcp
    for offset in carried:
        dx = (offset - .5) * PITCH if vacuum else 0
        prism(x + dx, y, z - BOX_HEIGHT, 9, 9, BOX_HEIGHT, carton, "#7f4b29")
    tool_colors = ("#678399", "#486679", "#324c60")
    if vacuum:
        prism(x, y, z + 5, 6, 5, 7, tool_colors, "#263e50")
        prism(x, y, z + 3, PITCH, 9, 3, tool_colors, "#263e50")
        for sign in (-1, 1):
            prism(x + sign * PITCH / 2, y, z, 6, 6, 3, ("#416863", "#294a46", "#233b38"), "#243d39")
    else:
        prism(x, y, z + 6, 13, 6, 6, tool_colors, "#263e50")
        gap = 10 if carried else 15
        for sign in (-1, 1):
            prism(x + sign * gap, y, z - 8, 2, 4, 15, tool_colors, "#263e50")
