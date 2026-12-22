"""P-018 demonstration sheet. All geometry is in millimetres in model space.

The end-cover circles are owned by the workflow compiler, never by this plan.
This makes it possible to change just the eight bores in the finished drawing.
"""

from math import atan2, cos, pi, radians, sin

from profiles import CENTERS, profiles

CENTER = (339.5, 184.0)
HOUSING = (81.0, 184.0)
PITCH = 42
SPEC = {
    "kind": "flange",
    "center": list(CENTER),
    "layer": "M-FLANGE",
    "outer_diameter": 116,
    "hub_diameter": 54,
    "bore_diameter": 40,
    "pitch_diameter": PITCH * 2,
    "count": 8,
    "start_angle": 22.5,
    "hole_diameter": 9,
}
# AutoCAD Color Index, lineweight in hundredths of a millimetre.
LAYERS = {
    "M-FLANGE": (7, 40),
    "P-OUTLINE": (7, 35),
    "P-FINE": (8, 18),
    "P-AXIS": (134, 13),
    "P-SUN": (22, 40),
    "P-PLANET": (154, 30),
    "P-RING": (156, 35),
    "P-HATCH": (8, 13),
    "P-DIM": (166, 20),
    "P-INK": (7, 25),
    "P-ACCENT": (22, 35),
    "P-BOM": (7, 18),
    "P-FRAME": (7, 50),
    "P-GRID": (9, 18),
    "P-HAIR": (8, 13),
}
PARTS = [
    ["01", "P-101", "Housing", "1", "Aluminium", "Flanged"],
    ["02", "P-102", "Internal gear", "1", "Steel", "60 teeth"],
    ["03", "P-103", "Planet gear", "3", "Steel", "21 teeth"],
    ["04", "P-104", "Sun gear", "1", "Steel", "18 teeth"],
    ["05", "P-105", "Planet carrier", "1", "Steel", "3 stations"],
    ["06", "P-106", "Output shaft", "1", "Steel", "Coaxial"],
    ["07", "P-107", "Bearing", "1", "Bearing steel", "Output"],
    ["08", "P-108", "End cover", "1", "Aluminium", "8 through holes"],
]


def polar(center, r, angle):
    return center[0] + r * cos(angle), center[1] + r * sin(angle)


def bolt_centers(center=CENTER):
    return [polar(center, PITCH, radians(22.5 + 45 * i)) for i in range(8)]


def pocket(center, angle=0, width=4.6):
    """Closed arcuate pocket with two tangent round caps between fasteners."""
    sweep = radians(5.65)
    a, b = angle - sweep, angle + sweep
    points = []
    for origin, radius, start, span in (
        (center, PITCH + width, a, 2 * sweep),
        (polar(center, PITCH, b), width, b, pi),
        (center, PITCH - width, b, -2 * sweep),
        (polar(center, PITCH, a), width, a + pi, pi),
    ):
        points.extend(polar(origin, radius, start + span * i / 20) for i in range(20))
    return points


def plan(name, steps):
    return {
        "plan_id": "p018-" + name,
        "units": "mm",
        "description": "P-018 / " + name,
        "risk_level": "medium",
        "requires_confirmation": True,
        "steps": steps,
    }


class Sheet:
    def __init__(self):
        self.steps = []

    def step(self, op, **args):
        name = f"plate_{len(self.steps):04d}"
        step = {"step_id": name, "op": op, "writes": True, "args": args}
        self.steps.append(step)
        return step

    def repeat(self, seed, center, count=8):
        name = seed["step_id"]
        seed["save_as"] = "$" + name
        x, y = center
        repeat = self.step("array_polar", handle="$" + name, count=count, fill_angle=360, center_x=x, center_y=y)
        repeat["depends_on"] = [name]

    def circle(self, center, r, layer="P-OUTLINE"):
        return self.step("draw_circle", center_x=center[0], center_y=center[1], radius=r, layer=layer)

    def line(self, start, end, layer="P-FINE"):
        return self.step("draw_line", start_x=start[0], start_y=start[1], end_x=end[0], end_y=end[1], layer=layer)

    def poly(self, points, layer="P-OUTLINE", closed=True):
        return self.step("draw_polyline", points=[v for xy in points for v in xy], closed=closed, layer=layer)

    def text(self, x, y, value, height=2.0, layer="P-INK"):
        return self.step("draw_text", insert_x=x, insert_y=y, text=value, height=height, layer=layer)

    def cross(self, center, r, layer="P-AXIS"):
        x, y = center
        return self.line((x - r, y), (x + r, y), layer), self.line((x, y - r), (x, y + r), layer)

    def balloon(self, item, anchor, elbow, center):
        x, y = center
        self.circle(center, 3.6, "P-INK")
        self.text(x - 1.38, y - 1.02, f"{item:02d}", 2.05)
        self.line(anchor, elbow, "P-DIM")
        self.line(elbow, (x + (3.6 if elbow[0] > x else -3.6), y), "P-DIM")
        self.circle(anchor, 0.48, "P-DIM")

    def housing(self, center, cover=False):
        self.cross(center, 61)
        for r in (57, 52, 51.3, 35.2):
            self.circle(center, r, "P-FINE")
        self.circle(center, PITCH, "P-AXIS")
        bolt = bolt_centers(center)[0]
        for width, layer in ((4.6, "P-OUTLINE"), (4.0, "P-FINE")):
            self.repeat(self.poly(pocket(center, width=width), layer), center)
        self.repeat(self.circle(bolt, 6.9, "P-OUTLINE"), center)
        self.repeat(self.circle(bolt, 6.5, "P-FINE"), center)
        if cover:
            for edge in self.cross(bolt, 8.4):
                self.repeat(edge, center)
            for r in (20.8, 26.4, 29.5, 30.2, 32.5):
                self.circle(center, r, "P-FINE")
        else:
            self.circle(center, 58)
            self.circle(center, 34, "P-RING")
            self.repeat(self.circle(bolt, 5.8), center)
            self.repeat(self.circle(bolt, 5.3, "P-HAIR"), center)
            self.repeat(self.poly([polar(bolt, 3.35, i * pi / 3) for i in range(6)]), center)

    def gear(self, name, points, origin, k=1):
        x, y = origin
        shifted = [(x + k * px, y + k * py) for px, py in points]
        if name == "ring":
            self.poly(shifted, "P-RING")
            self.circle(origin, 32.7 * k, "P-FINE")
            return
        planet = name.startswith("planet")
        center = x + k * CENTERS[name][0], y + k * CENTERS[name][1]
        color = "P-PLANET" if planet else "P-SUN"
        self.poly(shifted, color)
        self.circle(center, (8.68 if planet else 7.18) * k, "P-FINE")
        if planet:
            self.circle(center, 4 * k)
            self.circle(center, 4.7 * k, color)
            self.circle(center, 3.6 * k, "P-FINE")
            self.cross(center, 5.35 * k)
            for i in range(3):
                bolt = polar(center, 6.73 * k, pi * (2 * i / 3 + 0.5))
                self.circle(bolt, 1.18 * k, color)
                self.circle(bolt, 1.42 * k, "P-FINE")
        else:
            self.circle(origin, 5.1 * k)
            self.circle(origin, 5.92 * k, color)
            self.poly(
                [(x + a * k, y + b * k) for a, b in ((-1.25, 4.94), (1.25, 4.94), (1.25, 6.2), (-1.25, 6.2))],
                "P-OUTLINE",
            )

    def front(self):
        self.housing(HOUSING)
        self.circle(HOUSING, 19.5, "P-AXIS")
        for name, outline in profiles().items():
            self.gear(name, outline, HOUSING)
        self.balloon(1, (46, 226), (32, 241), (21, 241))
        self.balloon(2, (102, 209.7), (130, 241), (141, 241))
        self.balloon(3, (59, 170), (30, 127), (21, 127))
        self.balloon(4, (85.5, 179), (131, 127), (141, 127))

    def cover(self):
        self.housing(CENTER, cover=True)
        x, y = CENTER
        self.balloon(8, (376.5, 223), (390, 241), (401, 241))
        self.step("add_linear_dimension", x1=x - 58, y1=y, x2=x + 58, y2=y, text_x=x, text_y=117, layer="P-DIM")
        angle = radians(36)
        a, b = polar(CENTER, 20, angle), polar(CENTER, -20, angle)
        self.step(
            "add_diametric_dimension",
            chord1_x=a[0],
            chord1_y=a[1],
            chord2_x=b[0],
            chord2_y=b[1],
            leader_length=0,
            layer="P-DIM",
        )
        dimension = self.steps[-1]
        dimension["save_as"] = "$bore_dimension"
        self.step("set_dimension_text_position", handle="$bore_dimension", text_x=x + 6, text_y=y + 4.36)[
            "depends_on"
        ] = [dimension["step_id"]]
        self.line((318.6, 227.6), (300, 242.5), "P-DIM")
        self.line((300, 242.5), (281, 242.5), "P-DIM")
        self.text(281, 244.5, "8x PCD 84", 2.2, "P-DIM")
        self.line((360.2, 140.1), (379, 127), "P-DIM")
        self.line((379, 127), (395, 127), "P-DIM")
        self.text(379.2, 129, "8x THRU", 2.05, "P-DIM")

    def detail(self):
        origin = (55, 34)
        for name, points in profiles().items():
            if name in {"sun", "planet_1"}:
                self.gear(name, points, origin, 2)
            elif name == "ring":
                # Cut the ring at two root spaces for a 4:1 mesh detail.
                angle = radians(31)
                points = [p for p in points if abs(atan2(p[0], p[1])) < angle]
                i = min(range(len(points)), key=lambda j: atan2(points[j][1], points[j][0]))
                points = points[i:] + points[:i]
                start, end = [atan2(py, px) for px, py in (points[0], points[-1])]
                outer = [polar((0, 0), 34, end + (start - end) * i / 32) for i in range(33)]
                self.poly([(55 + 2 * px, 34 + 2 * py) for px, py in points + outer], "P-RING")
        self.circle(origin, 18, "P-AXIS")
        self.circle((55, 73), 21, "P-AXIS")
        self.cross(origin, 22)
        self.line((55, 56), (55, 104), "P-AXIS")
        self.line((29, 73), (81, 73), "P-AXIS")
        for item, anchor, height in (("02", (34, 96), 92), ("03", (43, 63), 60), ("04", (42, 24), 21)):
            self.line(anchor, (26, height), "P-DIM")
            self.line((26, height), (15, height), "P-DIM")
            self.text(15, height + 1.5, item, 2.2)
        # This detail is drawn twice full size. Keep its pitch callout separate
        # from native dimensions in the three 1:1 model views.
        for y in (34, 73):
            self.line((80, y), (93, y), "P-DIM")
            self.line((89, y - 1), (91, y + 1), "P-DIM")
        self.line((90, 34), (90, 73), "P-DIM")
        self.text(82, 51, "19.5", 2.4, "P-DIM")

    def frame(self):
        # Top band, three aligned views, enlarged detail and change-independent parts list.
        self.poly([(7, 7), (413.5, 7), (413.5, 290), (7, 290)], "P-FRAME")
        self.line((7, 267), (413.5, 267), "P-FRAME")
        self.line((7, 108), (413.5, 108), "P-FRAME")
        for x in (147, 273):
            self.line((x, 108), (x, 267), "P-GRID")
        for x in (101, 216):
            self.line((x, 7), (x, 108), "P-FINE")
        for i in range(5):
            self.line((14 + i * 2.5, 274), (19 + i * 2.5, 283), "P-ACCENT")
        self.text(34, 274, "ORBIT", 9)
        self.text(76, 275, "PLANETARY DRIVE", 5.8)
        self.text(228, 279, "DESIGN STUDY    /    SINGLE STAGE", 2.4)
        self.text(228, 273, "FIXED RING     +     SUN INPUT     +     CARRIER OUTPUT", 1.8, "P-FINE")
        self.line((340, 267), (340, 290), "P-FINE")
        self.text(347, 275, "P-018", 7, "P-ACCENT")
        self.text(385, 279, "SHEET  01", 2.6)
        self.text(385, 273, "A1   /   mm", 2.1)
        views = [
            (13, 256, "01", "Gear train", "COVER REMOVED"),
            (153, 256, "02", "Axial section", "THROUGH PIN"),
            (279, 256, "03", "End cover", "PCD 84"),
            (13, 101, "04", "Mesh", "4:1"),
        ]
        for x, y, num, title, note in views:
            self.text(x, y, num, 3.3, "P-ACCENT")
            self.line((x + 7, y - 0.5), (x + 7, y + 4), "P-FINE")
            self.text(x + 10, y, title, 3.3)
            self.text(x + (49 if num != "04" else 70), y + 0.3, note, 1.8, "P-FINE")
        self.text(107, 98, "05", 3.3, "P-ACCENT")
        self.line((114, 97.5), (114, 102), "P-FINE")
        self.text(117, 98, "Stage geometry", 3.3)
        self.text(107, 83, "4.333", 8, "P-RING")
        self.text(141, 83, "/  1", 4, "P-RING")
        self.text(161, 88, "REDUCTION", 2.3)
        self.text(161, 83, "1 + 60 / 18", 2.3, "P-FINE")
        for i, (label, value) in enumerate(
            [
                ("Module", "1.0 mm"),
                ("Pressure angle", "20%%d"),
                ("Sun  /  planet  /  ring", "18  /  21  /  60 T"),
                ("Planet centres", "3x 120%%d  /  R19.5"),
                ("Fastener pattern", "8x 45%%d  /  R42"),
            ]
        ):
            y = 71 - 8 * i
            self.line((107, y + 5), (209, y + 5), "P-GRID")
            self.text(107, y, label, 2.25)
            self.text(161, y, value, 2.25, "P-RING")
        self.line((107, 34), (209, 34), "P-GRID")
        self.text(107, 28, "REFERENCE DRAWING", 2.3, "P-ACCENT")
        self.text(107, 22, "Tooth profiles show nominal motion. Fits, tolerances", 1.9)
        self.text(107, 17, "and load ratings are outside the scope of this study.", 1.9)
        self.text(107, 12, "Dimensions in mm. Do not scale from the print.", 1.9)
        self.line((216, 35), (413.5, 35), "P-FINE")
        self.text(221, 28, "BEST-CAD-MCP     /     AUTOCAD", 2.35, "P-FINE")
        self.text(221, 15, "Planetary drive", 6)
        for x, title, body in ((309, "REFERENCE", "P-018"), (348, "SCALE", "2:1"), (378, "SERIES", "1.10")):
            self.line((x, 7), (x, 35), "P-FINE")
            self.text(x + 5, 28, title, 1.9, "P-FINE")
            self.text(x + 5, 15, body, 4.3)
        for x in (81, 210, 339.5):
            for y in (7, 290):
                self.line((x, y - 1.5), (x, y + 1.5), "P-FRAME")

    def parts_list(self):
        table = self.step(
            "add_table", insert_x=220, insert_y=104, rows=10, columns=6, row_height=6.2, column_width=25, layer="P-BOM"
        )
        table["save_as"] = "$parts"

        def update(op, **kwargs):
            self.step(op, table_handle="$parts", check_collisions=False, **kwargs)["depends_on"] = [table["step_id"]]

        rows = [
            ["PARTS LIST   /   PRINCIPAL COMPONENTS"],
            ["ITEM", "PART", "DESCRIPTION", "QTY", "MATERIAL", "DETAIL"],
            *PARTS,
        ]
        for row, fields in enumerate(rows):
            for col, value in enumerate(fields):
                update("edit_table_cell", row=row, col=col, text=value)
        update(
            "format_table",
            column_widths=[15, 24, 46, 15, 39, 50],
            row_heights=[8, 7] + [6.2] * 8,
            title_text_height=2.6,
            header_text_height=1.8,
            data_text_height=2.05,
            cell_margin_horizontal=1.6,
            cell_margin_vertical=0.6,
        )


def plate_plan():
    from section import section_steps

    sheet = Sheet()
    sheet.frame()
    sheet.front()
    sheet.cover()
    sheet.detail()
    sheet.steps.extend(section_steps())
    sheet.parts_list()
    return plan("assembly", sheet.steps)
