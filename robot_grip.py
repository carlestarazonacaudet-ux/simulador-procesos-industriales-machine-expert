"""Célula de agarre con dos cintas y un palet."""

import threading
from math import dist
from time import monotonic
from tkinter import Canvas, StringVar, ttk

from modbus import ProtocolError, parse_address
from simulation import (AddressField, bind_address_field, check_addresses, configured, simulation_speed_control,
                        startup_error)
from grip_scene import BOX_HEIGHT, draw_scene, station


TOOLS = ("Pinza", "Placa de ventosas")
SIGNALS = {
    "feed_run": "Marcha entrada",
    "feed_sensor": "Sensor entrada",
    "exit_run": "Marcha salida",
    "exit_sensor": "Sensor salida",
    "auto_start": "Iniciar ciclo ↑",
    "auto_busy": "Ciclo ocupado",
    "auto_done": "Ciclo terminado",
    "auto_fault": "Fallo de ciclo",
    "raise": "Subir ↑",
    "lower": "Bajar ↑",
    "pick": "Agarrar ↑",
    "release": "Soltar ↑",
    "jog_move": "Mover jog ↑",
    "jog_x": "Jog X",
    "jog_y": "Jog Y",
    "jog_z": "Jog Z",
}
JOG_WORDS = ("jog_x", "jog_y", "jog_z")
ROBOT_COMMANDS = ("auto_start", "raise", "lower", "pick", "release", "jog_move")
INPUT_SIGNALS = ("feed_run", "exit_run", *ROBOT_COMMANDS, *JOG_WORDS)
FEED, PALLET, EXIT = (0, 1), (3, 4), (6, 7)
PICK_ROW, LOAD_ROW, SENSOR_ROW = 2, 0, 2
ROWS, COLS, MAX_STACK = 4, 8, 4
TRAVEL_HEIGHT = MAX_STACK + 2
BELT_INTERVAL = 0.7
SAMPLE_MS = 100


class GripCell:
    def __init__(self):
        self.boxes = {}
        self.carried = ()
        self.position = (0, PICK_ROW)
        self.height = TRAVEL_HEIGHT
        self.removed = 0

    def stack(self, column, row):
        return self.boxes.get((column, row), 0)

    def footprint(self, tool):
        column, row = self.position
        return tuple((column + offset, row) for offset in range(1 if tool == TOOLS[0] else 2))

    def move(self, position):
        if self.height != TRAVEL_HEIGHT:
            return "Sube la herramienta antes de moverla."
        self.position = position
        return "Posición seleccionada."

    def lower(self, tool):
        self.height = self.support_height(tool)
        return "Herramienta a la altura de trabajo."

    def support_height(self, tool):
        cells = self.footprint(tool)
        return max(self.stack(*cells[offset]) for offset in (self.carried or range(len(cells))))

    def pick(self, tool):
        cells = self.footprint(tool)
        if not all(column in FEED and row == PICK_ROW for column, row in cells):
            return "Recoge las cajas en la zona de recogida de la cinta de entrada."
        offsets = tuple(offset for offset, cell in enumerate(cells)
                        if self.stack(*cell) and self.stack(*cell) == self.height)
        if not offsets:
            return "No hay cajas en contacto. Espera a que lleguen y baja la herramienta."
        for offset in offsets:
            del self.boxes[cells[offset]]
        self.carried = offsets
        self.height -= 1
        return f"Cajas sujetas: {len(offsets)}."

    def place(self, tool):
        footprint = self.footprint(tool)
        cells = [footprint[offset] for offset in self.carried]
        columns = {column for column, _ in cells}
        if columns <= set(PALLET):
            if any(self.stack(*cell) >= MAX_STACK for cell in cells):
                return "El palet admite hasta cuatro cajas por pila."
        elif columns <= set(EXIT) and self.position[1] == LOAD_ROW:
            if any(self.stack(*cell) for cell in cells):
                return "La entrada de la cinta de salida está ocupada."
        else:
            return "Suelta las cajas sobre el palet o en la zona de carga de salida."
        if any(self.stack(*cell) != self.height for cell in cells):
            return "Baja la carga hasta el apoyo. Las cajas necesitan apoyos de igual altura."
        for cell in cells:
            self.boxes[cell] = self.stack(*cell) + 1
        self.carried = ()
        self.height += 1
        return "Cajas depositadas."

    def advance(self, feed, exit_belt):
        if feed:
            for column in FEED:
                for row in range(PICK_ROW - 1, -1, -1):
                    self.shift(column, row)
                self.boxes.setdefault((column, 0), 1)
        if exit_belt:
            for column in EXIT:
                self.removed += self.boxes.pop((column, ROWS - 1), 0)
                for row in range(ROWS - 2, -1, -1):
                    self.shift(column, row)

    def shift(self, column, row):
        source, target = (column, row), (column, row + 1)
        if source in self.boxes and target not in self.boxes:
            self.boxes[target] = self.boxes.pop(source)

    def sensors(self):
        return (any(self.stack(column, PICK_ROW) for column in FEED),
                any(self.stack(column, SENSOR_ROW) for column in EXIT))


class RobotGripSimulator:
    def __init__(self, parent, endpoint, exchange, save, compatibility):
        self.parent, self.endpoint, self.exchange = parent, endpoint, exchange
        self.save, self.compatibility = save, compatibility
        self.cancel = self.timer = None
        self.worker = None
        self.animation = None
        self.auto_steps = None
        self.auto_done = self.auto_fault = False
        self.previous_commands = {}
        self.running_belts = (False, False)
        self.next_step = [None, None]
        self.belt_time = 0.0
        self.last_belt_tick = None
        self.mapping = {}
        self.cell = GripCell()
        self.fields = {"tool": StringVar(value=TOOLS[0])}
        self.fields.update({key: StringVar() for key in ("pickup", "destination")})
        self.tool = TOOLS[0]
        self.pose = self.target_pose()
        self.status = StringVar(value="En pausa")
        self.summary = StringVar()

        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x")
        self.start_button = ttk.Button(toolbar, text="Iniciar")
        self.start_button.pack(side="left")
        self.fields["velocidad_simulacion"], self.simulation_speed = simulation_speed_control(toolbar)
        ttk.Label(toolbar, text="Herramienta").pack(side="left", padx=(12, 5))
        self.selector = ttk.Combobox(toolbar, textvariable=self.fields["tool"], values=TOOLS,
                                     state="readonly", width=18)
        self.selector.pack(side="left")
        self.selector.bind("<<ComboboxSelected>>", self.select_tool)
        ttk.Button(toolbar, text="Reiniciar célula", command=self.clear_cell).pack(side="right")

        settings = ttk.Frame(parent)
        settings.pack(fill="x", pady=8)
        self.entries = []
        signal_groups = (("Bits de las cintas", 4), ("Bits del ciclo automático", 8), ("Mando manual por PLC", 16))
        first = 0
        for index, (title, end) in enumerate(signal_groups):
            signals = ttk.LabelFrame(settings, text=title, padding=6)
            signals.pack(side="left", fill="both", expand=True, padx=(0, 6) if index < 2 else 0)
            if index == 0:
                belt_signals = signals
            for offset, (key, label) in enumerate(tuple(SIGNALS.items())[first:end]):
                row, column = divmod(offset, 4)
                ttk.Label(signals, text=label).grid(row=row * 2, column=column, sticky="w", padx=4)
                field = self.fields[key] = StringVar()
                entry = ttk.Entry(signals, textvariable=field, width=9)
                entry.grid(row=row * 2 + 1, column=column, sticky="ew", padx=4)
                entry.bind("<FocusOut>", lambda event: self.save())
                bind_address_field(entry, field)
                signals.columnconfigure(column, weight=1)
                self.entries.append(entry)
            first = end
        self.local_buttons = []
        self.local_run = [False, False]
        for column, label in enumerate(("Entrada", "Salida")):
            button = ttk.Button(belt_signals, text=f"{label} manual",
                                command=lambda index=column: self.toggle_belt(index))
            button.grid(row=2, column=column * 2, columnspan=2, pady=(4, 0))
            self.local_buttons.append(button)

        views = ttk.Frame(parent)
        views.pack(fill="both", expand=True)
        views.columnconfigure(0, weight=2)
        views.columnconfigure(1, weight=3)
        views.rowconfigure(0, weight=1)
        self.canvas = Canvas(views, background="#eef3f6", highlightthickness=0, height=260, width=400)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda event: self.draw())
        self.canvas.bind("<Button-1>", self.select_position)
        self.scene = Canvas(views, background="#f4f8fa", highlightthickness=0, height=260, width=540)
        self.scene.grid(row=0, column=1, sticky="nsew")
        self.scene.bind("<Configure>", lambda event: self.draw_robot())
        actions = ttk.Frame(parent)
        actions.pack(fill="x", pady=(8, 3))
        self.actions = []
        for label, action in (("Subir", self.raise_tool), ("Bajar", self.lower_tool),
                              ("Agarrar", self.pick_box), ("Soltar", self.place_box)):
            button = ttk.Button(actions, text=label, command=action)
            button.pack(side="left", padx=(0, 6))
            self.actions.append(button)
        self.jog_entries = []
        for axis, initial in (("X", "1"), ("Y", str(PICK_ROW + 1)), ("Z", str(TRAVEL_HEIGHT))):
            ttk.Label(actions, text=axis).pack(side="left", padx=(6, 3))
            entry = ttk.Entry(actions, width=4)
            entry.insert(0, initial)
            entry.pack(side="left")
            self.jog_entries.append(entry)
        self.jog_button = ttk.Button(actions, text="Mover jog", command=self.move_manual_jog)
        self.jog_button.pack(side="left", padx=6)
        ttk.Label(actions, textvariable=self.summary).pack(side="right")
        teaching = ttk.Frame(parent)
        teaching.pack(fill="x", pady=3)
        self.teach_buttons = {}
        for key, label in (("pickup", "Grabar agarre"), ("destination", "Grabar destino")):
            button = ttk.Button(teaching, text=label, command=lambda key=key: self.teach(key))
            button.pack(side="left", padx=(0, 6))
            self.teach_buttons[key] = button
        self.cycle_button = ttk.Button(teaching, text="Probar ciclo", command=self.start_cycle)
        self.cycle_button.pack(side="left")
        self.program = StringVar()
        ttk.Label(teaching, textvariable=self.program).pack(side="right")
        ttk.Label(parent, textvariable=self.status).pack(anchor="w")
        self.update_controls()

    def load(self, settings):
        for key, value in settings.items():
            if key in self.fields and (key != "tool" or value in TOOLS):
                self.fields[key].set(value)

    def reset_session(self):
        self.pause()
        self.tool = self.fields["tool"].get()
        self.clear_cell()

    def clear_cell(self):
        self.stop_animation()
        self.auto_steps = None
        self.auto_done = self.auto_fault = False
        self.cell = GripCell()
        self.pose = self.target_pose()
        self.local_run = [False, False]
        self.running_belts = (False, False)
        self.next_step = [None, None]
        self.status.set("Selecciona una casilla para mover la herramienta." if self.cancel else "En pausa")
        self.refresh()

    def select_tool(self, event):
        self.tool = self.fields["tool"].get()
        column, row = self.cell.position
        if self.tool == TOOLS[1] and column == COLS - 1:
            self.cell.position = (column - 1, row)
        self.pose = self.target_pose()
        self.save()
        self.refresh()

    def toggle(self):
        if self.cancel is not None:
            self.pause()
            return
        if self.worker is not None:
            self.status.set("Esperando que termine la consulta anterior.")
            return
        try:
            fields = []
            for key, label in SIGNALS.items():
                raw = self.fields[key].get().strip()
                try:
                    address = parse_address(raw) if raw else None
                    if address:
                        word = not address.coil and address.bit is None
                        if word != (key in JOG_WORDS):
                            raise ValueError("Asigna una palabra %MW completa." if key in JOG_WORDS
                                             else "Asigna una dirección de bit.")
                except ValueError as error:
                    raise ValueError(f"{configured(label, raw)}. {error}") from None
                fields.append(AddressField(label, raw, address))
            check_addresses(fields)
            words = [field for field in fields if field.address and not field.address.coil and field.address.bit is None]
            bits = [field for field in fields if field.address and field.address.bit is not None]
            check_addresses(words, bits, shared_word=True)
            self.mapping = {key: field.address for key, field in zip(SIGNALS, fields)}
            if self.mapping["jog_move"] and not (self.mapping["jog_x"] and self.mapping["jog_y"]):
                raise ValueError("Mover jog requiere las direcciones Jog X y Jog Y.")
            self.target = self.endpoint() if any(self.mapping.values()) else None
        except ValueError as error:
            startup_error(self.parent, "Robot de agarre", self.status, error)
            return
        self.mask_fallback = self.compatibility.get()
        self.next_step = [None, None]
        self.belt_time = 0.0
        self.last_belt_tick = None
        self.previous_commands.clear()
        self.auto_done = self.auto_fault = False
        self.cancel = threading.Event()
        self.start_button.configure(text="Pausar")
        self.status.set("Selecciona una casilla para mover la herramienta.")
        self.save()
        self.refresh()
        self.step_belts()

    def pause(self):
        if self.cancel is None:
            return
        self.cancel.set()
        self.cancel = None
        self.stop_animation()
        self.pose = self.target_pose()
        self.auto_steps = None
        if self.timer is not None:
            self.parent.after_cancel(self.timer)
            self.timer = None
        self.running_belts = (False, False)
        self.start_button.configure(text="Iniciar")
        self.status.set("En pausa")
        self.refresh()

    def toggle_belt(self, index):
        self.local_run[index] = not self.local_run[index]

    def step_belts(self):
        self.timer = None
        if self.cancel is None:
            return
        if self.target is None:
            self.apply_belt_commands(self.local_run)
            return
        result = []
        cancel = self.cancel
        feed_sensor, exit_sensor = self.cell.sensors()
        outputs = {"feed_sensor": feed_sensor, "exit_sensor": exit_sensor,
                   "auto_busy": self.auto_steps is not None, "auto_done": self.auto_done,
                   "auto_fault": self.auto_fault}
        args = (cancel, self.target, self.mapping, self.mask_fallback, outputs, result)
        self.worker = threading.Thread(target=self.exchange_belts, args=args, daemon=True)
        self.worker.start()
        self.parent.after(20, self.poll, cancel, result)

    def exchange_belts(self, cancel, target, mapping, compatibility, outputs, result):
        try:
            for key, value in outputs.items():
                if mapping[key]:
                    self.exchange(*target, mapping[key], int(value), compatibility, cancelled=cancel)
            commands = {key: self.exchange(*target, mapping[key], cancelled=cancel) if mapping[key] else None
                        for key in INPUT_SIGNALS}
        except (OSError, ProtocolError) as error:
            result.append((None, str(error)))
        else:
            result.append((commands, None))

    def poll(self, cancel, result):
        if self.worker.is_alive():
            self.parent.after(20, self.poll, cancel, result)
            return
        self.worker = None
        if self.cancel is not cancel:
            return
        commands, error = result[0]
        if error:
            self.running_belts = (False, False)
            self.previous_commands.clear()
            if self.auto_steps is not None and self.mapping["auto_start"]:
                self.stop_animation()
                self.pose = self.target_pose()
                self.finish_cycle("Ciclo interrumpido por pérdida de comunicación.")
            self.status.set(f"Error de comunicación de las cintas · {error}")
        else:
            if self.status.get().startswith("Error de comunicación"):
                self.status.set("Comunicación restablecida.")
            self.handle_robot_commands(commands)
            self.apply_belt_commands(tuple(local if command is None else bool(command)
                                           for local, command in zip(self.local_run,
                                                                     (commands["feed_run"], commands["exit_run"]))))
            return
        self.refresh()
        self.timer = self.parent.after(SAMPLE_MS, self.step_belts)

    def apply_belt_commands(self, commands):
        now = monotonic()
        if self.last_belt_tick is not None:
            elapsed = min(BELT_INTERVAL, now - self.last_belt_tick)
            self.belt_time += elapsed * self.simulation_speed.get()
        self.last_belt_tick = now
        steps = []
        for index, running in enumerate(commands):
            count = 0
            deadline = self.next_step[index]
            if not running:
                self.next_step[index] = None
            elif deadline is None:
                count = 1
                self.next_step[index] = self.belt_time + BELT_INTERVAL
            elif self.belt_time >= deadline:
                count = int((self.belt_time - deadline) / BELT_INTERVAL) + 1
                self.next_step[index] = deadline + count * BELT_INTERVAL
            steps.append(count)
        self.running_belts = tuple(commands)
        for step in range(max(steps)):
            self.cell.advance(step < steps[0], step < steps[1])
        self.refresh()
        self.timer = self.parent.after(SAMPLE_MS, self.step_belts)

    def handle_robot_commands(self, commands):
        edges = [key for key in ROBOT_COMMANDS if commands[key] and self.previous_commands.get(key) == 0]
        self.previous_commands = {key: commands[key] for key in ROBOT_COMMANDS}
        if not edges or self.auto_steps is not None:
            return
        if len(edges) != 1:
            self.status.set("Activa un solo mando de robot a la vez.")
            return
        if self.animation is not None:
            self.status.set("Espera a que termine el movimiento antes de enviar otro mando.")
            return
        command = edges[0]
        if command == "auto_start":
            self.start_cycle()
        elif command == "jog_move":
            z = commands["jog_z"] if self.mapping["jog_z"] else TRAVEL_HEIGHT
            self.move_jog(commands["jog_x"], commands["jog_y"], z)
        elif command == "pick" and self.cell.carried:
            self.status.set("La herramienta ya sujeta cajas.")
        elif command == "release" and not self.cell.carried:
            self.status.set("La herramienta está vacía.")
        else:
            actions = {"raise": self.raise_tool, "lower": self.lower_tool,
                       "pick": self.pick_box, "release": self.place_box}
            actions[command]()

    def move_manual_jog(self):
        try:
            x, y, z = (int(entry.get()) for entry in self.jog_entries)
        except ValueError:
            self.status.set("Introduce coordenadas X, Y y Z enteras.")
            return
        self.move_jog(x, y, z)

    def move_jog(self, x, y, z):
        max_x = COLS - (self.tool == TOOLS[1])
        if not (1 <= x <= max_x and 1 <= y <= ROWS and 0 <= z <= TRAVEL_HEIGHT):
            self.status.set(f"Jog fuera de rango · X 1–{max_x}, Y 1–{ROWS}, Z 0–{TRAVEL_HEIGHT}.")
            return
        target = (x - 1, y - 1)

        def move_vertical():
            if z < self.cell.support_height(self.tool):
                self.status.set("Jog Z por debajo de las cajas o del apoyo.")
                return
            self.cell.height = z
            self.status.set(f"Posición jog X {x}, Y {y}, Z {z}.")
            self.animate()

        def move_horizontal():
            self.cell.move(target)
            self.status.set(f"Moviendo a X {x}, Y {y}.")
            self.animate(move_vertical)

        if target == self.cell.position:
            move_vertical()
        elif self.cell.height == TRAVEL_HEIGHT:
            move_horizontal()
        else:
            self.cell.height = TRAVEL_HEIGHT
            self.status.set("Elevando la herramienta antes del jog horizontal.")
            self.animate(move_horizontal)

    def raise_tool(self):
        self.cell.height = TRAVEL_HEIGHT
        self.status.set("Herramienta arriba. Selecciona una casilla para moverla.")
        self.animate()

    def lower_tool(self):
        self.status.set(self.cell.lower(self.tool))
        self.animate()

    def pick_box(self):
        self.status.set(self.cell.pick(self.tool))
        self.refresh()

    def place_box(self):
        self.status.set(self.cell.place(self.tool))
        self.refresh()

    def target_pose(self):
        column, row = self.cell.position
        center = column + .5 if self.tool == TOOLS[1] else column
        x, y = station(center, row)
        return x, y, (self.cell.height + bool(self.cell.carried)) * BOX_HEIGHT

    def stop_animation(self):
        if self.animation is not None:
            self.parent.after_cancel(self.animation)
            self.animation = None

    def animate(self, on_complete=None):
        origin, goal = self.pose, self.target_pose()
        duration = max(.10, dist(origin, goal) / 150)
        last_frame = monotonic()
        simulated_elapsed = 0.0

        def frame():
            nonlocal last_frame, simulated_elapsed
            now = monotonic()
            simulated_elapsed += (now - last_frame) * self.simulation_speed.get()
            last_frame = now
            elapsed = min(1, simulated_elapsed / duration)
            fraction = elapsed * elapsed * (3 - 2 * elapsed)
            self.pose = tuple(a + (b - a) * fraction for a, b in zip(origin, goal))
            if elapsed < 1:
                self.animation = self.parent.after(20, frame)
                self.draw_robot()
            else:
                self.animation = None
                self.refresh()
                if self.auto_steps is not None:
                    self.run_cycle_step()
                elif on_complete is not None:
                    on_complete()

        self.animation = self.parent.after(0, frame)
        self.refresh()

    def draw_robot(self):
        draw_scene(self.scene, self.pose, self.cell.boxes, self.cell.carried, self.tool == TOOLS[1])

    def position_allowed(self, key, position):
        column, row = position
        columns = {column, column + 1} if self.tool == TOOLS[1] else {column}
        if not 0 <= row < ROWS:
            return False
        if key == "pickup":
            return row == PICK_ROW and columns <= set(FEED)
        return columns <= set(PALLET) or (row == LOAD_ROW and columns <= set(EXIT))

    def taught_position(self, key):
        try:
            column, row = map(int, self.fields[key].get().split(","))
        except ValueError:
            return None
        return column, row

    def teach(self, key):
        position = self.cell.position
        if not self.position_allowed(key, position):
            area = "la zona de recogida" if key == "pickup" else "el palet o la carga de salida"
            self.status.set(f"Coloca la herramienta sobre {area} antes de grabar.")
            return
        self.fields[key].set(f"{position[0]},{position[1]}")
        self.status.set("Posición de agarre grabada." if key == "pickup" else "Posición de destino grabada.")
        self.save()
        self.refresh()

    def start_cycle(self):
        pickup, destination = (self.taught_position(key) for key in ("pickup", "destination"))
        if not all(position is not None and self.position_allowed(key, position)
                   for key, position in (("pickup", pickup), ("destination", destination))):
            self.finish_cycle("Graba el agarre y el destino para la herramienta seleccionada.")
            return
        if self.cell.carried or self.animation is not None:
            self.finish_cycle("El ciclo requiere una herramienta libre y parada.")
            return
        self.auto_done = self.auto_fault = False
        self.auto_steps = iter((("Subiendo la herramienta", self.raise_tool),
                                ("Buscando la recogida", lambda: self.move_to(pickup)),
                                ("Bajando a la recogida", self.lower_tool),
                                ("Agarrando cajas", self.pick_box),
                                ("Elevando las cajas", self.raise_tool),
                                ("Trasladando las cajas", lambda: self.move_to(destination)),
                                ("Bajando al destino", self.lower_tool),
                                ("Soltando cajas", self.place_box),
                                ("Retirando la herramienta", self.raise_tool)))
        self.run_cycle_step()

    def run_cycle_step(self):
        step = next(self.auto_steps, None)
        if step is None:
            self.finish_cycle()
            return
        label, action = step
        action()
        if (action == self.pick_box and not self.cell.carried
                or action == self.place_box and self.cell.carried):
            self.finish_cycle(self.status.get())
            return
        self.status.set(f"Ciclo automático · {label}")
        if self.animation is None:
            self.run_cycle_step()

    def finish_cycle(self, error=None):
        self.auto_steps = None
        self.auto_done = error is None
        self.auto_fault = error is not None
        self.status.set(f"Fallo de ciclo · {error}" if error else "Ciclo terminado.")
        self.refresh()

    def move_to(self, position):
        self.status.set(self.cell.move(position))
        self.animate()

    def select_position(self, event):
        if self.cancel is None or self.animation is not None or self.auto_steps is not None:
            return
        left, top, size = self.layout()
        column, row = int((event.x - left) // size), int((event.y - top) // size)
        last_column = COLS - (2 if self.tool == TOOLS[1] else 1)
        if 0 <= column <= last_column and 0 <= row < ROWS:
            self.move_to((column, row))

    def update_controls(self):
        active = self.cancel is not None
        carrying = bool(self.cell.carried)
        moving = self.animation is not None or self.auto_steps is not None
        manual = active and not moving
        self.selector.configure(state="disabled" if moving or carrying or self.cell.height != TRAVEL_HEIGHT
                                else "readonly")
        for entry in self.entries:
            entry.configure(state="disabled" if active else "normal")
        for index, button in enumerate(self.actions):
            enabled = manual and (index < 2 or carrying == (index == 3))
            button.configure(state="normal" if enabled else "disabled")
        self.jog_button.configure(state="normal" if manual else "disabled")
        for button in self.teach_buttons.values():
            button.configure(state="normal" if manual and not carrying else "disabled")
        programmed = all((position := self.taught_position(key)) is not None
                         and self.position_allowed(key, position) for key in self.teach_buttons)
        self.cycle_button.configure(state="normal" if manual and programmed and not carrying else "disabled")
        positions = []
        for key, label in (("pickup", "Agarre"), ("destination", "Destino")):
            position = self.taught_position(key)
            if position is None:
                description = "sin grabar"
            elif not self.position_allowed(key, position):
                description = "regrabar para esta herramienta"
            else:
                description = f"{position[0] + 1}, {position[1] + 1}"
            positions.append(f"{label} {description}")
        self.program.set("  ·  ".join(positions))
        for index, (button, key, name) in enumerate(zip(self.local_buttons, ("feed_run", "exit_run"),
                                                        ("Entrada", "Salida"))):
            button.configure(state="normal" if active and not self.mapping.get(key) else "disabled",
                             text=f"{name}: {'parar' if self.local_run[index] else 'arrancar'}")

    def refresh(self):
        self.update_controls()
        self.draw()
        self.draw_robot()

    def layout(self):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        size = max(1, min((width - 40) / COLS, (height - 75) / ROWS))
        return (width - COLS * size) / 2, 42, size

    def draw(self):
        canvas = self.canvas
        canvas.delete("all")
        feed_sensor, exit_sensor = self.cell.sensors()
        column, row = self.cell.position
        self.summary.set(f"X {column + 1} Y {row + 1} Z {self.cell.height}  ·  Sujetas {len(self.cell.carried)}"
                         f"  ·  Retiradas {self.cell.removed}")
        left, top, size = self.layout()
        if size < 15:
            return
        for columns, name, fill in ((FEED, "Cinta de entrada ↓", "#d7e5ed"),
                                    (PALLET, "Palet", "#e9d6b4"),
                                    (EXIT, "Cinta de salida ↓", "#d7e5ed")):
            center = left + (columns[0] + 1) * size
            canvas.create_text(center, 20, text=name, font=("Segoe UI", 11, "bold"), fill="#203847")
            for column in columns:
                for row in range(ROWS):
                    x, y = left + column * size, top + row * size
                    canvas.create_rectangle(x, y, x + size, y + size, fill=fill, outline="#7893a2")
                    count = self.cell.stack(column, row)
                    if count:
                        canvas.create_rectangle(x + size * .19, y + size * .17, x + size * .81, y + size * .78,
                                                fill="#cc8c4c", outline="#75471f", width=2)
                        canvas.create_text(x + size / 2, y + size * .47, text=str(count), fill="#23190e")
            if columns != PALLET:
                index = int(columns == EXIT)
                enabled = self.running_belts[index]
                detected = (feed_sensor, exit_sensor)[index]
                text = f"{'Marcha' if enabled else 'Parada'}  ·  Sensor {'ON' if detected else 'OFF'}"
                canvas.create_text(center, top + (ROWS + .20) * size, text=text, fill="#203847")
        for columns, row, label, color in ((FEED, PICK_ROW, "Recogida", "#236d55" if feed_sensor else "#526b78"),
                                           (EXIT, LOAD_ROW, "Carga", "#526b78"),
                                           (EXIT, SENSOR_ROW, "Sensor", "#236d55" if exit_sensor else "#526b78")):
            y = top + (row + 1) * size
            x = left + columns[0] * size
            canvas.create_line(x, y - 4, x + 2 * size, y - 4, fill=color, width=3)
            canvas.create_text(x + size, y - 8, text=label, anchor="s", fill=color)
        for offset, (column, row) in enumerate(self.cell.footprint(self.tool)):
            x, y = left + column * size, top + row * size
            canvas.create_rectangle(x + 3, y + 3, x + size - 3, y + size - 3,
                                    outline="#0755a1", width=3, dash=(5, 3) if self.cell.height else ())
            if offset in self.cell.carried:
                canvas.create_oval(x + size * .33, y + size * .30, x + size * .67, y + size * .64,
                                   fill="#0755a1", outline="white", width=2)
