"""Simulación de un depósito con válvulas y sensores conectados por Modbus."""

import math
import queue
import re
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import colorchooser, messagebox, ttk
from itertools import combinations, product

from modbus import Address, ProtocolError, parse_address

SAMPLE_MS = 250
TANK_SENSOR_NUMBERS = range(1, 6)
DEFAULT_TANK_COLOR = "#38a1d1"
TANK_COMMANDS = (
    ("agitador_horario", "Agitador horario"),
    ("agitador_antihorario", "Agitador antihorario"),
    ("aire_direccion", "Electroválvula de aire"),
)


def scrollable_content(parent, *, padding=(0, 0, 6, 0), **canvas_options):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    canvas = tk.Canvas(frame, highlightthickness=0, **canvas_options)
    canvas.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal = ttk.Scrollbar(frame, orient="horizontal", command=canvas.xview)
    horizontal.grid(row=1, column=0, sticky="ew")
    canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    content = ttk.Frame(canvas, padding=padding)
    window = canvas.create_window(0, 0, window=content, anchor="nw")

    def update_region(event):
        viewport_width = canvas.winfo_width()
        needed_width = content.winfo_reqwidth()
        canvas.itemconfigure(window, width=max(viewport_width, needed_width))
        canvas.configure(scrollregion=(0, 0, max(viewport_width, needed_width), content.winfo_reqheight()))
        if needed_width > viewport_width:
            horizontal.grid()
        else:
            horizontal.grid_remove()
            canvas.xview_moveto(0)

    def scroll(event):
        widget = parent.winfo_containing(event.x_root, event.y_root)
        while widget is not None:
            if widget is frame:
                canvas.yview_scroll(-int(event.delta / 120), "units")
                return "break"
            widget = widget.master

    canvas.bind("<Configure>", update_region)
    content.bind("<Configure>", update_region)
    parent.winfo_toplevel().bind("<MouseWheel>", scroll, add="+")
    return content


def configured(label, value):
    return f"{label} = {value!r}" if value != "" else f"{label} = (vacío)"


@dataclass(frozen=True)
class AddressField:
    label: str
    raw: str
    address: Address | None

    def describe(self):
        address = self.address
        mapped = f"bobina %M{address.index}" if address.coil else f"palabra %MW{address.index}"
        if address.bit is not None:
            mapped += f", bit {address.bit}"
        return f"{configured(self.label, self.raw)} ({mapped})"


def check_addresses(first, second=None, *, shared_word=False):
    pairs = combinations(first, 2) if second is None else product(first, second)
    for left, right in pairs:
        a, b = left.address, right.address
        if a is None or b is None:
            continue
        if a == b:
            reason = "Dirección duplicada"
        elif shared_word and not a.coil and not b.coil and a.index == b.index:
            reason = f"Solapamiento en %MW{a.index}"
        else:
            continue
        raise ValueError(f"{reason}\n{left.describe()}\n{right.describe()}")


def startup_error(parent, title, status, error):
    status.set(str(error).replace("\n", " · "))
    messagebox.showerror(f"No se pudo iniciar {title}", str(error), parent=parent)


def draw_flow_direction(canvas, x, y, flow, *, half_height=24):
    if math.isclose(flow, 0, abs_tol=1e-9):
        canvas.create_line(x - 15, y, x + 15, y, fill="#243746", width=4,
                           capstyle="round", tags="caudal-neto")
        return
    direction = half_height if flow > 0 else -half_height
    for color, width, shape in (("#f1f5f9", 12, (15, 18, 8)), ("#17496b", 6, (13, 16, 6))):
        canvas.create_line(x, y + direction, x, y - direction, fill=color, width=width,
                           arrow="last", arrowshape=shape, tags="caudal-neto")


def draw_vessel(canvas, left, top, right, bottom, level, color=DEFAULT_TANK_COLOR):
    canvas.create_rectangle(left, top, right, bottom, fill="#ffffff", outline="")
    if level:
        waterline = bottom - level * (bottom - top)
        canvas.create_rectangle(left, waterline, right, bottom, fill=color, outline="")
    canvas.create_rectangle(left, top, right, bottom, outline="#29485c", width=2)


def vessel_color(raw, default):
    return raw if re.fullmatch(r"#[0-9a-fA-F]{6}", raw) else default


def vessel_color_picker(parent, default):
    frame = ttk.Frame(parent)
    value = tk.StringVar(value=default)
    swatch = tk.Canvas(frame, width=19, height=13, bg=default, highlightthickness=1,
                       highlightbackground="#64748b")
    swatch.pack(side="left", padx=(0, 6))

    def choose():
        _, selected = colorchooser.askcolor(vessel_color(value.get(), default),
                                            title="Color del depósito", parent=frame)
        if selected:
            value.set(selected)

    button = ttk.Button(frame, text="Elegir color…", command=choose)
    button.pack(side="left")
    value.trace_add("write", lambda *_: swatch.configure(bg=vessel_color(value.get(), default)))
    return frame, value, button


def agitator_direction(states):
    clockwise, counterclockwise, _ = states
    if clockwise is None or counterclockwise is None:
        return 0
    return int(clockwise) - int(counterclockwise)


def draw_agitator_blades(canvas, x, y, angle, direction, tag, radius=24):
    color = "#8b430d" if direction else "#344b60"
    for blade in range(3):
        phase = angle + blade * math.tau / 3
        tip_x = x + radius * math.cos(phase)
        tip_y = y + radius * 0.46 * math.sin(phase)
        canvas.create_line(x, y, tip_x, tip_y, fill=color, width=7, capstyle="round", tags=tag)
    canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill="#e2edf4", outline=color, tags=tag)


def draw_air_bubbles(canvas, outlets, y, phase, tag):
    for index, outlet in enumerate(outlets):
        for bubble in range(4):
            rise = (phase + bubble * 8 + index * 4) % 32
            x = outlet + 5 * math.sin(rise / 5 + index)
            center_y = y - 3 - rise
            radius = 2 + rise / 25
            canvas.create_oval(x - radius, center_y - radius, x + radius, center_y + radius,
                               outline="#08676c", fill="#d7f9fa", tags=tag)


def optional_address(name, raw, *, boolean):
    if not raw:
        return None
    value = f"%MW{raw}" if not boolean and raw.isascii() and raw.isdecimal() else raw
    try:
        address = parse_address(value)
    except ValueError as error:
        raise ValueError(f"{configured(name, raw)}. {error}") from None
    if boolean != (address.coil or address.bit is not None):
        expected = "una dirección booleana" if boolean else "una palabra %MW completa"
        raise ValueError(f"{configured(name, raw)}. Se requiere {expected}.")
    return address


def normalize_address_field(variable):
    raw = variable.get()
    value = raw.strip().upper()
    if getattr(variable, "numeric_word_address", False) and value.isascii() and value.isdecimal():
        value = f"%MW{value}"
    try:
        parse_address(value)
    except ValueError:
        return
    value = "%" + value.lstrip("%")
    if value != raw:
        variable.set(value)


def normalize_address_fields(fields):
    for variable in fields.values():
        if getattr(variable, "modbus_address", False):
            normalize_address_field(variable)


def bind_address_field(editor, variable, *, numeric_word=False):
    variable.modbus_address = True
    variable.numeric_word_address = numeric_word
    for event in ("<FocusOut>", "<Return>"):
        editor.bind(event, lambda event: normalize_address_field(variable), add="+")


def simulation_speed_control(parent, controls=None, *, label="Velocidad ×"):
    value, current = controls if controls is not None else (tk.StringVar(value="1,0"), tk.DoubleVar(value=1.0))
    ttk.Label(parent, text=label).pack(side="left", padx=(12, 4))
    entry = ttk.Entry(parent, textvariable=value, width=5)
    entry.pack(side="left")

    def format_speed(number):
        return f"{number:.1f}".replace(".", ",")

    def read_speed(*_):
        try:
            speed = float(value.get().replace(",", "."))
        except ValueError:
            return
        if 1 <= speed <= 20:
            current.set(round(speed, 1))

    def commit(event):
        value.set(format_speed(current.get()))

    def slide(raw):
        formatted = format_speed(float(raw))
        if value.get() != formatted:
            value.set(formatted)
        else:
            read_speed()

    if controls is None:
        value.trace_add("write", read_speed)
    entry.bind("<FocusOut>", commit)
    entry.bind("<Return>", commit)
    ttk.Scale(parent, from_=1, to=20, variable=current, command=slide, length=125).pack(side="left", padx=4)
    return value, current


@dataclass(frozen=True)
class Valve:
    address: Address | None
    minimum: int
    maximum: int
    max_flow: float

    def decoded_value(self, word):
        if self.minimum < 0 and word >= 32768:
            return word - 65536
        return word

    def opening(self, word):
        value = self.decoded_value(word)
        return max(0.0, min(1.0, (value - self.minimum) / (self.maximum - self.minimum)))


def nonnegative_number(raw, title):
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        raise ValueError(f"{configured(title, raw)}. Introduce un número.") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{configured(title, raw)}. Introduce un número positivo o cero.")
    return value


def parse_valve(raw, low, high, max_flow, name):
    original = raw
    if raw.isascii() and raw.isdecimal():
        raw = f"%MW{raw}"
    try:
        address = parse_address(raw) if raw else None
    except ValueError as error:
        raise ValueError(f"{configured(f'{name} / Dirección', original)}. {error}") from None
    if address is not None and (address.coil or address.bit is not None):
        raise ValueError(f"{configured(f'{name} / Dirección', original)}. Se requiere una palabra %MW completa.")
    detail = f"{name} / {configured('Mínimo', low)} · {configured('Máximo', high)} · {configured('Dirección', original)}"
    try:
        minimum = int(low)
        maximum = int(high)
    except ValueError:
        raise ValueError(f"{detail}. El rango debe contener dos enteros.") from None
    upper_limit = 32767 if minimum < 0 else 65535
    if not -32768 <= minimum < maximum <= upper_limit:
        raise ValueError(f"{detail}. El rango debe ser ascendente y caber en una palabra.")
    return Valve(address, minimum, maximum, nonnegative_number(max_flow, f"El caudal de {name}"))


@dataclass(frozen=True)
class Sensor:
    threshold: float
    address: Address | None


@dataclass(frozen=True)
class Tank:
    capacity: float
    inlet: Valve
    outlet: Valve
    sensors: tuple[Sensor | None, ...]
    commands: tuple[Address | None, ...] = (None, None, None)
    volume_output: Address | None = None

    def net_flow(self, openings):
        incoming = openings[0] * self.inlet.max_flow
        outgoing = openings[1] * self.outlet.max_flow
        return incoming - outgoing

    def advance(self, volume, openings, seconds):
        return max(0.0, min(self.capacity, volume + self.net_flow(openings) * seconds / 60))


class TankSimulator:
    defaults = {
        "capacidad": "100",
        "entrada_direccion": "", "entrada_min": "0", "entrada_max": "100", "entrada_caudal": "20",
        "salida_direccion": "", "salida_min": "0", "salida_max": "100", "salida_caudal": "20",
        "s1_direccion": "", "s1_nivel": "25", "s2_direccion": "", "s2_nivel": "75",
        "s3_direccion": "", "s3_nivel": "", "s4_direccion": "", "s4_nivel": "",
        "s5_direccion": "", "s5_nivel": "",
        "agitador_horario": "", "agitador_antihorario": "", "aire_direccion": "", "volumen_mw": "",
    }

    def __init__(self, parent, endpoint, exchange, save, compatibility):
        self.parent = parent
        self.endpoint = endpoint
        self.exchange = exchange
        self.save = save
        self.compatibility = compatibility
        self.saved = {}
        self.fields = {}
        self.editors = []
        self.config = None
        self.cancel = None
        self.in_flight = False
        self.timer = None
        self.animation_timer = None
        self.rotor_angles = [0.0, 0.0]
        self.rotor_centers = ()
        self.command_states = (False, False, False)
        self.agitator_angle = 0.0
        self.air_phase = 0.0
        self.results = queue.Queue()
        self.volume = 0.0
        self.openings = None
        self.words = (None, None)
        self.sample_time = None
        self.confirmed = (None,) * len(TANK_SENSOR_NUMBERS)
        self.status = tk.StringVar(value="Configura al menos una dirección Modbus.")

        selector = ttk.Frame(parent)
        selector.pack(fill="x", pady=(0, 8))
        self.start_button = ttk.Button(selector, text="Iniciar", command=self.toggle)
        self.start_button.pack(side="left")
        self.fields["velocidad_simulacion"], self.simulation_speed = simulation_speed_control(selector)

        content = ttk.Frame(parent)
        content.pack(fill="both", expand=True)
        controls = ttk.Frame(content)
        controls.pack(side="left", anchor="n", padx=(0, 14))
        tank_settings = ttk.Frame(controls)
        tank_settings.grid(row=0, column=0, sticky="w")
        self.field(tank_settings, "capacidad", "Capacidad (L)", 0, 0)
        color_picker, self.fields["color"], color_button = vessel_color_picker(tank_settings, DEFAULT_TANK_COLOR)
        color_picker.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
        self.editors.append(color_button)

        valves = ttk.LabelFrame(controls, text="Válvulas", padding=8)
        valves.grid(row=1, column=0, sticky="ew", pady=(8, 6))
        for column, (key, title) in enumerate((("entrada", "Entrada"), ("salida", "Salida")), start=1):
            ttk.Label(valves, text=title).grid(row=0, column=column, sticky="w", padx=4)
            for row, (suffix, description) in enumerate((
                ("direccion", "Dirección %MW"), ("min", "Valor mínimo"),
                ("max", "Valor máximo"), ("caudal", "Caudal máximo (L/min)"),
            ), start=1):
                self.field(valves, f"{key}_{suffix}", description, row, column, shared_label=True)
        ttk.Label(valves, text="Una dirección vacía deja esa válvula cerrada.").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(3, 0),
        )

        sensors = ttk.LabelFrame(controls, text="Sensores de nivel", padding=8)
        sensors.grid(row=2, column=0, sticky="ew")
        ttk.Label(sensors, text="Umbral (L)").grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(sensors, text="Dirección BOOL (opcional)").grid(row=0, column=2, sticky="w", padx=4)
        for index in TANK_SENSOR_NUMBERS:
            ttk.Label(sensors, text=f"Sensor {index}").grid(row=index, column=0, sticky="w")
            self.field(sensors, f"s{index}_nivel", None, index, 1, shared_label=True)
            self.field(sensors, f"s{index}_direccion", None, index, 2, shared_label=True)

        accessories = ttk.LabelFrame(controls, text="Agitación, aire y volumen", padding=8)
        accessories.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        for row, (key, title) in enumerate(TANK_COMMANDS):
            self.field(accessories, key, f"{title} (BOOL)", row, 0)
        self.field(accessories, "volumen_mw", "Volumen actual → %MW", 3, 0)

        display = ttk.Frame(content)
        display.pack(side="left", fill="both", expand=True)
        self.summary = tk.StringVar()
        self.flows = tk.StringVar()
        self.calibration = tk.StringVar()
        ttk.Label(display, textvariable=self.summary, font=("Segoe UI", 13, "bold")).pack(anchor="w")
        ttk.Label(display, textvariable=self.flows).pack(anchor="w", pady=(2, 4))
        ttk.Label(display, textvariable=self.calibration).pack(anchor="w", pady=(0, 4))
        self.canvas = tk.Canvas(display, background="#f1f5f9", highlightthickness=0,
                                width=430, height=270)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda event: self.draw())
        ttk.Label(parent, textvariable=self.status, wraplength=980).pack(anchor="w", pady=(6, 0))
        for variable in self.fields.values():
            variable.trace_add("write", self.preview)
        self.draw()

    def field(self, parent, key, title, row, column, shared_label=False):
        if title is not None and (not shared_label or column == 1):
            ttk.Label(parent, text=title).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        value = tk.StringVar(value=self.defaults[key])
        editor = ttk.Entry(parent, textvariable=value, width=12)
        editor.grid(row=row, column=column if shared_label else 1, sticky="w", padx=4, pady=2)
        self.fields[key] = value
        if key.endswith("_direccion") or key in ("agitador_horario", "agitador_antihorario", "volumen_mw"):
            bind_address_field(editor, value, numeric_word=key in ("entrada_direccion", "salida_direccion", "volumen_mw"))
        self.editors.append(editor)

    def load(self, saved):
        if not isinstance(saved, dict):
            return
        self.saved = {key: saved[key] for key in self.fields if isinstance(saved.get(key), str)}
        for key, value in self.saved.items():
            self.fields[key].set(value)
        self.draw()

    def reset_session(self):
        self.config = None
        self.volume = 0.0
        self.openings = None
        self.words = (None, None)
        self.command_states = (False, False, False)
        self.status.set("Configura al menos una dirección Modbus.")
        self.draw()

    def configuration(self, fields):
        capacity = nonnegative_number(fields["capacidad"], "Depósito / Capacidad (L)")
        if capacity == 0:
            raise ValueError(f"{configured('Depósito / Capacidad (L)', fields['capacidad'])}. Debe ser mayor que cero.")
        valves = [
            parse_valve(fields[f"{key}_direccion"], fields[f"{key}_min"], fields[f"{key}_max"],
                        fields[f"{key}_caudal"], f"Válvulas / {key.capitalize()}")
            for key in ("entrada", "salida")
        ]
        valve_fields = [
            AddressField(f"Válvulas / {key.capitalize()} / Dirección", fields[f"{key}_direccion"], valve.address)
            for key, valve in zip(("entrada", "salida"), valves)
        ]
        sensors = []
        sensor_fields = []
        for index in TANK_SENSOR_NUMBERS:
            raw = fields.get(f"s{index}_direccion", "")
            level = fields.get(f"s{index}_nivel", "")
            if not level and not raw:
                sensors.append(None)
                continue
            name = f"Sensores de nivel / Sensor {index}"
            threshold = nonnegative_number(level, f"{name} / Umbral (L)")
            if threshold > capacity:
                raise ValueError(f"{name}: {configured('Umbral (L)', level)} supera la capacidad de {capacity:g} L. "
                                 f"{configured('Bit', raw)}.")
            address = optional_address(f"{name} / Bit", raw, boolean=True)
            sensors.append(Sensor(threshold, address))
            sensor_fields.append(AddressField(f"{name} / Bit", raw, address))
        command_fields = []
        for key, name in TANK_COMMANDS:
            raw = fields.get(key, "")
            command_fields.append(AddressField(name, raw, optional_address(name, raw, boolean=True)))
        raw = fields.get("volumen_mw", "")
        output = optional_address("Volumen actual", raw, boolean=False)
        if output is not None and capacity > 65535:
            raise ValueError("Volumen actual: la capacidad máxima con salida %MW es de 65535 L.")
        word_fields = [*valve_fields, AddressField("Volumen actual", raw, output)]
        bit_fields = [*sensor_fields, *command_fields]
        check_addresses(bit_fields)
        check_addresses(word_fields)
        check_addresses(bit_fields, word_fields, shared_word=True)
        if not any(field.address is not None for field in (*word_fields, *bit_fields)):
            raise ValueError("Configura al menos una dirección Modbus.")
        return Tank(capacity, *valves, tuple(sensors), tuple(field.address for field in command_fields), output)

    def toggle(self):
        if self.cancel is not None:
            self.pause()
            return
        fields = {key: field.get().strip() for key, field in self.fields.items()}
        try:
            config = self.configuration(fields)
            endpoint = self.endpoint()
        except ValueError as error:
            startup_error(self.parent, "el depósito", self.status, error)
            return
        old_settings, self.saved = self.saved, fields
        if not self.save():
            self.saved = old_settings
            self.status.set("No se pudo guardar la configuración del depósito.")
            return
        self.config = config
        self.volume = min(self.volume, config.capacity)
        self.openings = None
        self.words = (None, None)
        self.sample_time = None
        self.command_states = (False, False, False)
        self.confirmed = (None,) * len(config.sensors)
        self.cancel = threading.Event()
        self.target = endpoint
        self.start_button.configure(text="Pausar")
        for editor in self.editors:
            editor.configure(state="disabled")
        self.status.set(f"Leyendo consignas en {endpoint[0]}:{endpoint[1]} (unidad {endpoint[2]})…")
        self.draw()
        self.schedule(0)

    def pause(self):
        if self.cancel is None:
            return
        self.cancel.set()
        self.cancel = None
        if self.timer is not None:
            self.parent.after_cancel(self.timer)
            self.timer = None
        if self.animation_timer is not None:
            self.parent.after_cancel(self.animation_timer)
            self.animation_timer = None
        self.start_button.configure(text="Iniciar")
        for editor in self.editors:
            editor.configure(state="normal")
        self.status.set("Simulación en pausa.")
        self.draw()

    def schedule(self, delay=SAMPLE_MS):
        if self.cancel is not None and not self.in_flight and self.timer is None:
            self.timer = self.parent.after(delay, self.sample)

    def sample(self):
        self.timer = None
        self.in_flight = True
        cancellation = self.cancel
        args = (cancellation, self.config, self.target, self.compatibility.get(), self.volume,
                self.openings, self.sample_time, self.confirmed, self.simulation_speed.get())
        threading.Thread(target=self.cycle, args=args, daemon=True).start()
        self.parent.after(15, self.poll, cancellation)

    def cycle(self, cancellation, config, endpoint, compatibility, volume, openings, old_time, confirmed,
              simulation_speed=1.0):
        errors = (OSError, ProtocolError)
        readings = [0.0, 0.0]
        words = [None, None]
        failures = []
        for index, (name, valve) in enumerate((("Entrada", config.inlet), ("Salida", config.outlet))):
            if valve.address is None:
                continue
            try:
                word = self.exchange(*endpoint, valve.address, cancelled=cancellation)
                if cancellation.is_set():
                    self.results.put(None)
                    return
                words[index] = valve.decoded_value(word)
                readings[index] = valve.opening(word)
            except errors as error:
                readings[index] = None
                failures.append(f"{name} %MW{valve.address.index}: {error}")
        now = None if failures else time.monotonic()
        if now is not None and old_time is not None:
            volume = config.advance(volume, openings, (now - old_time) * simulation_speed)
        if now is None:
            failures.insert(0, "Nivel congelado.")
        commands = [False, False, False]
        for index, ((_, name), address) in enumerate(zip(TANK_COMMANDS, config.commands)):
            if cancellation.is_set():
                self.results.put(None)
                return
            if address is not None:
                try:
                    commands[index] = bool(self.exchange(*endpoint, address, cancelled=cancellation))
                except errors as error:
                    commands[index] = None
                    failures.append(f"{name}: {error}")
        if config.volume_output is not None and not cancellation.is_set():
            try:
                self.exchange(*endpoint, config.volume_output, int(volume + 0.5), cancelled=cancellation)
            except errors as error:
                failures.append(f"Volumen actual: {error}")
        states = list(confirmed)
        for index, sensor in enumerate(config.sensors):
            if cancellation.is_set():
                self.results.put(None)
                return
            if sensor is None:
                continue
            state = int(volume >= sensor.threshold)
            if sensor.address is not None and state != states[index]:
                try:
                    self.exchange(*endpoint, sensor.address, state, compatibility, cancelled=cancellation)
                    states[index] = state
                except errors as error:
                    states[index] = None
                    failures.append(f"Sensor {index + 1}: {error}")
        self.results.put((volume, tuple(readings), tuple(words), now, tuple(states), tuple(commands),
                          " ".join(failures)))

    def poll(self, cancellation):
        try:
            result = self.results.get_nowait()
        except queue.Empty:
            self.parent.after(15, self.poll, cancellation)
            return
        self.in_flight = False
        if self.cancel is cancellation and result is not None:
            (self.volume, self.openings, self.words, self.sample_time, self.confirmed,
             self.command_states, error) = result
            self.status.set(error or "Simulación en marcha.")
            self.draw()
        self.schedule(0 if self.cancel is not cancellation else SAMPLE_MS)

    def preview(self, *_):
        if self.cancel is None:
            self.openings = None
            self.words = (None, None)
            self.draw()

    def draw(self):
        try:
            capacity = nonnegative_number(self.fields["capacidad"].get(), "La capacidad") or 1
        except ValueError:
            capacity = self.config.capacity if self.config else 100
        volume = min(capacity, self.volume)
        level = volume / capacity
        self.summary.set(f"Llenado {level:.1%}     {volume:.2f} / {capacity:g} L")
        self.draw_openings()

        canvas = self.canvas
        canvas.delete("all")
        width, height = max(430, canvas.winfo_width()), max(270, canvas.winfo_height())
        left, right = max(160, width * 0.27), width - max(110, width * 0.24)
        top, bottom = 43, height - 80
        color = vessel_color(self.fields["color"].get(), DEFAULT_TANK_COLOR)
        draw_vessel(canvas, left, top, right, bottom, level, color)
        inlet_x, inlet_y = 24, (top + bottom) / 2
        outlet_x, outlet_y = (left + right) / 2, height - 50
        entry_x = right - 13
        self.rotor_centers = ((inlet_x, inlet_y), (outlet_x, outlet_y))
        pipes = (
            (inlet_x, inlet_y, inlet_x, 20, entry_x, 20, entry_x, top + 12),
            (outlet_x, bottom, outlet_x, outlet_y, width - 18, outlet_y),
        )
        for index, (center, pipe) in enumerate(zip(self.rotor_centers, pipes)):
            opening = self.pump_opening(index)
            canvas.create_line(*pipe, fill="#344b60", width=9, joinstyle="round", capstyle="round")
            canvas.create_line(*pipe, fill="#38a1d1" if opening else "#a5b6c4", width=4,
                               joinstyle="round", arrow="last", arrowshape=(9, 10, 4))
            x, y = center
            canvas.create_oval(x - 15, y - 15, x + 15, y + 15, fill="#e2edf4",
                               outline="#344b60", width=3)
            name = ("Entrada", "Salida")[index]
            canvas.create_text(x, y + 19, anchor="n", text=f"{name}\n{opening * 100:.1f} %",
                               justify="center", fill="#243746", tags="rotulo-bomba")
        self.draw_rotors()
        labels = {-1: [], 1: []}
        for index in TANK_SENSOR_NUMBERS:
            try:
                threshold = nonnegative_number(self.fields[f"s{index}_nivel"].get(), "El umbral")
            except ValueError:
                continue
            if threshold > capacity:
                continue
            y = bottom - (threshold / capacity) * (bottom - top)
            active = volume >= threshold
            color = "#167642" if active else "#64748b"
            canvas.create_line(left, y, right, y, dash=(4, 3), fill=color, width=2)
            side = -1 if index % 2 else 1
            edge = left if side < 0 else right
            marker = edge + side * 10
            canvas.create_line(edge, y, marker, y, fill=color)
            canvas.create_oval(marker - 5, y - 5, marker + 5, y + 5,
                               fill=color if active else "#f1f5f9", outline=color, width=2)
            status = "Activo" if active else "Inactivo"
            labels[side].append((y, marker, color, f"S{index} · {threshold:g} L\n{status}"))

        for side, entries in labels.items():
            label_y = top - 34
            for position, (y, marker, color, label) in enumerate(sorted(entries)):
                last_y = bottom - 34 * (len(entries) - position - 1)
                label_y = max(label_y + 34, min(y, last_y))
                canvas.create_line(marker + side * 5, y, marker + side * 12, label_y, fill=color)
                canvas.create_text(marker + side * 15, label_y, anchor="e" if side < 0 else "w",
                                   justify="right" if side < 0 else "left", fill="#243746",
                                   text=label, width=85, tags="rotulo-sensor")

        if self.cancel is not None and self.openings is not None and None not in self.openings:
            draw_flow_direction(canvas, left + (right - left) * 0.18, (top + bottom) / 2,
                                self.config.net_flow(self.openings))
        agitator_x = left + (right - left) * 0.56
        agitator_y = top + (bottom - top) * 0.51
        self.agitator_center = (agitator_x, agitator_y)
        canvas.create_line(agitator_x, top, agitator_x, agitator_y, fill="#344b60", width=5)
        canvas.create_rectangle(agitator_x - 17, top - 16, agitator_x + 17, top + 3,
                                fill="#e2edf4", outline="#344b60", width=2)
        canvas.create_text(agitator_x - 21, top - 7, text="Agitador", anchor="e", fill="#243746")

        self.air_outlets = (left + (right - left) * 0.61, left + (right - left) * 0.83)
        self.air_y = bottom - 15
        air = self.cancel is not None and self.command_states[2]
        air_color = "#087d80" if air else "#64748b"
        manifold_y = bottom + 12
        valve_x = right + 17
        first, second = self.air_outlets
        for tube in ((first, self.air_y, first, manifold_y, valve_x + 13, manifold_y),
                     (second, self.air_y, second, manifold_y)):
            canvas.create_line(*tube, fill="#344b60", width=7, joinstyle="round")
            canvas.create_line(*tube, fill=air_color, width=3, joinstyle="round")
        canvas.create_rectangle(valve_x - 10, manifold_y - 8, valve_x + 10, manifold_y + 8,
                                outline=air_color, fill="#dbf4f3" if air else "#e2edf4", width=2)
        canvas.create_text(valve_x + 15, manifold_y, text="EV aire", anchor="w", fill="#243746")
        self.draw_accessories()
        if self.animation_timer is None and self.animation_active():
            self.animation_timer = self.parent.after(33, self.animate)

    def agitator_direction(self):
        return agitator_direction(self.command_states) if self.cancel is not None else 0

    def animation_active(self):
        return self.cancel is not None and (
            self.agitator_direction() or self.command_states[2]
            or any(self.pump_opening(index) for index in range(2))
        )

    def draw_accessories(self):
        canvas = self.canvas
        canvas.delete("accessory-animation")
        draw_agitator_blades(canvas, *self.agitator_center, self.agitator_angle,
                             self.agitator_direction(), "accessory-animation")
        if self.cancel is not None and self.command_states[2]:
            draw_air_bubbles(canvas, self.air_outlets, self.air_y, self.air_phase, "accessory-animation")

    def pump_opening(self, index):
        if self.cancel is None or self.openings is None:
            return 0.0
        return self.openings[index] or 0.0

    def draw_rotors(self):
        self.canvas.delete("rodete")
        for (x, y), angle in zip(self.rotor_centers, self.rotor_angles):
            for blade in range(3):
                phase = angle + blade * math.tau / 3
                tip_x = x + 10 * math.cos(phase)
                tip_y = y + 10 * math.sin(phase)
                self.canvas.create_line(x, y, tip_x, tip_y, width=4, capstyle="round",
                                        fill="#21688f", tags="rodete")
            self.canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill="#344b60",
                                    outline="", tags="rodete")

    def animate(self):
        self.animation_timer = None
        if not self.animation_active():
            return
        for index in range(2):
            opening = self.pump_opening(index)
            self.rotor_angles[index] = (self.rotor_angles[index] + math.tau * 0.066 * opening) % math.tau
        self.agitator_angle = (self.agitator_angle + 0.18 * self.agitator_direction()) % math.tau
        if self.command_states[2]:
            self.air_phase = (self.air_phase + 1.8) % 32
        self.draw_rotors()
        self.draw_accessories()
        self.animation_timer = self.parent.after(33, self.animate)

    def draw_openings(self):
        flows = []
        calibration = []
        for index, (key, name) in enumerate((("entrada", "Entrada"), ("salida", "Salida"))):
            try:
                minimum = int(self.fields[f"{key}_min"].get())
                maximum = int(self.fields[f"{key}_max"].get())
                if minimum < maximum:
                    calibration.append(f"{name}  {minimum} → 0 %   {(minimum + maximum) / 2:g} → 50 %   {maximum} → 100 %")
            except ValueError:
                pass
            if not self.fields[f"{key}_direccion"].get().strip():
                flows.append(f"{name} cerrada · 0 % · 0 L/min")
            elif self.openings is None or self.openings[index] is None or self.words[index] is None:
                flows.append(f"{name} · valor %MW pendiente")
            else:
                valve = (self.config.inlet, self.config.outlet)[index]
                opening = self.openings[index]
                flows.append(
                    f"{name} %MW{valve.address.index} = {self.words[index]} → "
                    f"{opening:.1%} · {opening * valve.max_flow:.2f} L/min"
                )
        self.flows.set("\n".join(flows))
        self.calibration.set("\n".join(calibration))
