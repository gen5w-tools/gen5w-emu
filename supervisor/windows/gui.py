"""Native update-folder builder and launcher for the Windows Gen5W runtime."""
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from supervisor.windows.image_builder import build_image, credentials_from_files, inspect_update
from supervisor.windows.runtime import Emulator


REPO = Path(__file__).resolve().parents[2]


def default_state_dir():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Gen5W Emulator"


def default_runtime_dir():
    import sys

    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).parent / "runtime")
    override = os.environ.get("GEN5W_QEMU_DIR")
    if override:
        return override
    for candidate in (Path(__file__).parent / "runtime", REPO / ".build/windows-runtime"):
        if (candidate / "qemu-system-aarch64.exe").is_file():
            return str(candidate)
    return ""


class Launcher:
    def __init__(self, root, state_dir=None):
        self.root = root
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.settings_path = self.state_dir / "launcher.json"
        self.emulator = None
        self.phase = "stopped"
        self.close_pending = False
        self.stop_pending = False
        self.nav_pending = False
        self.nav_emulator = None
        self.cancel_build = threading.Event()
        self.events = queue.Queue()
        self.fields = {}
        self.inputs = []
        self.wrapped = []
        self.status = tk.StringVar(value="Ready to build")
        self.message = tk.StringVar(value="Select your downloaded update folder, such as EV6. Do not select an individual .tar file.")
        self.package_info = tk.StringVar(value="No update folder checked yet.")
        self.credentials = tk.StringVar()
        settings, settings_error = {}, None
        try:
            settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(settings, dict):
                raise ValueError("expected an object")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            settings = {}
            settings_error = f"Saved choices could not be loaded: {error}. Choose your files again."
        self.include_maps = tk.BooleanVar(value=settings.get("include_maps") is True)
        self.audio = tk.BooleanVar(value=settings.get("audio") is True)
        self.ev6 = tk.BooleanVar(value=settings.get("ev6") is True)
        self.gps = tk.BooleanVar(value=settings.get("gps") is True)
        self.adb = tk.BooleanVar(value=settings.get("adb") is True)
        self.gps_latitude = tk.StringVar(value=str(settings.get("gps_latitude", "37.5665")))
        self.gps_longitude = tk.StringVar(value=str(settings.get("gps_longitude", "126.9780")))
        self.battery_soc = tk.StringVar(value=str(settings.get("battery_soc", "80")))
        self.ev_range_km = tk.StringVar(value=str(settings.get("ev_range_km", "320")))
        self.ambient_c = tk.StringVar(value=str(settings.get("ambient_c", "22")))
        self.driver_temp_c = tk.StringVar(value=str(settings.get("driver_temp_c", "22")))
        self.passenger_temp_c = tk.StringVar(value=str(settings.get("passenger_temp_c", "22")))
        self.vehicle_pending = False

        root.title("Gen5W Emulator")
        root.geometry("820x1040")
        root.minsize(720, 900)
        root.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure(".", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 20))
        style.configure("Status.TLabel", font=("Segoe UI", 11, "bold"))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        body = ttk.Frame(root, padding=24)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="Gen5W Emulator", style="Title.TLabel").grid(sticky="w")
        self._hint(body, "Have a Nudl download? Build an emulator image from its folder first.", 1, (4, 16))
        self.tabs = ttk.Notebook(body)
        self.tabs.grid(row=2, sticky="nsew")
        self.build_page = ttk.Frame(self.tabs, padding=16)
        self.image_page = ttk.Frame(self.tabs, padding=16)
        self.settings_page = ttk.Frame(self.tabs, padding=16)
        for page, title in ((self.build_page, "Build from update folder"),
                            (self.image_page, "Open existing image"), (self.settings_page, "Settings & logs")):
            page.columnconfigure(0, weight=1)
            self.tabs.add(page, text=title)

        self._hint(self.build_page, "Select the folder containing the downloaded .tar and .ver files. The builder creates one new .qcow2 file; your download is not changed.", 0, (0, 12))
        self._file_row(self.build_page, 1, "update", "Downloaded update folder", settings.get("update", ""), "folder")
        label = ttk.Label(self.build_page, textvariable=self.package_info, wraplength=680)
        label.grid(row=2, sticky="ew", pady=(0, 10))
        self.wrapped.append(label)
        self._file_row(self.build_page, 3, "output", "Save new emulator image as", settings.get("output", ""), "save")
        credential_row = ttk.Frame(self.build_page)
        credential_row.grid(row=4, sticky="ew", pady=(0, 8))
        credential_row.columnconfigure(0, weight=1)
        ttk.Label(credential_row, text="Package key:IV (required)").grid(sticky="w", pady=(0, 4))
        self.credential_entry = ttk.Entry(credential_row, textvariable=self.credentials, show="*")
        self.credential_entry.grid(row=1, sticky="ew")
        self.inputs.append(self.credential_entry)
        self.keys_button = ttk.Button(credential_row, text="Load key files…", command=self.load_keys)
        self.keys_button.grid(row=1, column=1, padx=(8, 0))
        self.inputs.append(self.keys_button)
        self._hint(self.build_page, "Load an existing image.dat + iv.dat pair, or paste KEY:IV (32 hex digits each). Files beside the update are detected automatically. Keys are never saved.", 5, (0, 8))
        maps = ttk.Checkbutton(self.build_page, text="Include navigation maps (more disk space and build time)", variable=self.include_maps)
        maps.grid(row=6, sticky="w", pady=(0, 8))
        self.inputs.append(maps)
        self._file_row(self.build_page, 7, "sest", "Factory certificates, if requested (sest_backup.img)", settings.get("sest", ""),
                       [("Factory certificate image", "*.img"), ("All files", "*")])
        self._hint(self.build_page, "Creates a 128 GB virtual disk; temporary files can need tens of GB free. Navigation software is included without maps. The builder reports if factory certificates are required.", 8, (0, 0))

        self._hint(self.image_page, "Already built an emulator image? Select that single .qcow2, .img, .raw or .bin file here. A Nudl .tar archive is not an emulator image.", 0, (0, 16))
        self._file_row(self.image_page, 1, "image", "Existing combined eMMC image", settings.get("image", ""),
                       [("Combined eMMC images", "*.qcow2 *.img *.raw *.bin"), ("All files", "*")])
        self._hint(self.image_page, "If you have an EV6 folder full of downloaded files instead, use Build from update folder. After a successful build, its image is selected here automatically.", 2, (8, 16))
        self._hint(self.image_page, "Your source image stays unchanged. Emulator changes are saved in a separate writable overlay.", 3, (0, 0))

        self._file_row(self.settings_page, 0, "runtime", "Windows runtime folder", settings.get("runtime", default_runtime_dir()), "folder")
        self._hint(self.settings_page, "Image building also needs the ext4 tools. Install them with: python scripts/runtime/windows_image_tools.py", 1, (0, 16))
        self._file_row(self.settings_page, 2, "rom", "R5 ROM (optional)", settings.get("rom", ""),
                       [("ROM files", "*.bin"), ("All files", "*")])
        self._file_row(self.settings_page, 3, "otp", "OTP seed (optional)", settings.get("otp", ""),
                       [("Binary files", "*.bin"), ("All files", "*")])
        self._hint(self.settings_page, "Leave ROM and seed empty for non-secure images. Secure images need your own files. A seed does not reset an existing VM.", 4, (0, 16))
        options = ttk.Frame(self.settings_page)
        options.grid(row=5, sticky="w", pady=(0, 4))
        self.audio_checkbox = ttk.Checkbutton(options, text="Enable sound", variable=self.audio)
        self.audio_checkbox.pack(side="left")
        self.ev6_checkbox = ttk.Checkbutton(options, text="Use Kia EV6 hardware profile (US)", variable=self.ev6)
        self.ev6_checkbox.pack(side="left", padx=(16, 0))
        self.inputs.extend((self.audio_checkbox, self.ev6_checkbox))
        self._hint(self.settings_page, "Both default off; stop to change them for the next start. Sound uses Windows output only. EV6 enables the physical NAV control; no image rebuild needed.", 6, (0, 12))
        extras = ttk.Frame(self.settings_page)
        extras.grid(row=7, sticky="w", pady=(0, 4))
        self.gps_checkbox = ttk.Checkbutton(extras, text="Enable GPS receiver", variable=self.gps)
        self.gps_checkbox.pack(side="left")
        self.adb_checkbox = ttk.Checkbutton(extras, text="Enable USB ADB listener", variable=self.adb)
        self.adb_checkbox.pack(side="left", padx=(16, 0))
        self.inputs.extend((self.gps_checkbox, self.adb_checkbox))
        gps_row = ttk.Frame(self.settings_page)
        gps_row.grid(row=8, sticky="ew", pady=(0, 8))
        ttk.Label(gps_row, text="GPS latitude").pack(side="left")
        self.gps_latitude_entry = ttk.Entry(gps_row, textvariable=self.gps_latitude, width=12)
        self.gps_latitude_entry.pack(side="left", padx=(8, 16))
        ttk.Label(gps_row, text="GPS longitude").pack(side="left")
        self.gps_longitude_entry = ttk.Entry(gps_row, textvariable=self.gps_longitude, width=12)
        self.gps_longitude_entry.pack(side="left", padx=(8, 0))
        self.inputs.extend((self.gps_latitude_entry, self.gps_longitude_entry))
        self._hint(self.settings_page, "GPS is off by default. The SoC clock already uses host UTC; the Android clock still needs GPS UTC, so enable GPS if the display shows --:--. Stop to change GPS or ADB. ADB only opens a local USB listener; stock firmware may not start adbd.", 9, (0, 12))
        self._hint(self.settings_page, "Host network cannot be enabled: this board has no Wi-Fi or Ethernet device. Fuel cannot be set: this EV profile has no evidenced fuel frames.", 10, (0, 12))
        vehicle = ttk.Frame(self.settings_page)
        vehicle.grid(row=11, sticky="ew", pady=(0, 8))
        for column, (label, variable, width) in enumerate((
                ("Battery %", self.battery_soc, 6),
                ("Range km", self.ev_range_km, 6),
                ("Ambient C", self.ambient_c, 5),
                ("Driver C", self.driver_temp_c, 5),
                ("Passenger C", self.passenger_temp_c, 5))):
            ttk.Label(vehicle, text=label).grid(row=0, column=column, sticky="w", padx=(0, 8))
            entry = ttk.Entry(vehicle, textvariable=variable, width=width)
            entry.grid(row=1, column=column, sticky="w", padx=(0, 12))
            setattr(self, ("battery_soc_entry", "ev_range_entry", "ambient_entry",
                           "driver_temp_entry", "passenger_temp_entry")[column], entry)
        self.apply_vehicle_button = ttk.Button(vehicle, text="Apply battery and climate", command=self.apply_vehicle)
        self.apply_vehicle_button.grid(row=1, column=5, sticky="w")
        self._hint(self.settings_page, "These values are sent by the diagnostic MICOM peer after Android's startup handshake. Battery is 5-100% in steps of 5. Climate is 14-32 C. Apply while running, or they are sent at the next start.", 12, (0, 12))
        self.log_button = ttk.Button(self.settings_page, text="Open runtime log", command=self.open_log, state="disabled")
        self.log_button.grid(row=13, sticky="w")

        actions = ttk.Frame(body)
        actions.grid(row=3, sticky="ew", pady=(16, 8))
        self.start_button = ttk.Button(actions, text="Build image", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="Stop", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=(8, 8))
        self.nav_button = ttk.Button(actions, text="NAV", command=self.tap_nav, state="disabled")
        self.nav_button.pack(side="left", padx=(0, 20))
        ttk.Label(actions, textvariable=self.status, style="Status.TLabel").pack(side="left")
        self.progress = ttk.Progressbar(body, mode="indeterminate")
        self.progress.grid(row=4, sticky="ew", pady=(0, 8))
        self.progress.grid_remove()
        message = ttk.Label(body, textvariable=self.message, wraplength=720)
        message.grid(row=5, sticky="ew")
        self.wrapped.append(message)
        self._hint(body, "Vulkan when available, otherwise CPU · diagnostic MICOM · sound off by default", 6, (16, 0))
        body.bind("<Configure>", self._wrap)
        self.tabs.bind("<<NotebookTabChanged>>", lambda _: self._controls())
        if settings.get("image"):
            self.tabs.select(self.image_page)
            self.status.set("Stopped")
            self.message.set("Choose Start emulator to open the saved image.")
        if not self.fields["runtime"].get():
            self.message.set("Choose the built Windows runtime folder in Settings & logs before building or starting.")
        if settings_error:
            self.message.set(settings_error)
        for variable in (*self.fields.values(), self.credentials, self.ev6):
            variable.trace_add("write", lambda *_: self._controls())
        self.fields["update"].trace_add("write", lambda *_: self.package_info.set("Folder has not been checked yet."))
        self._controls()
        root.after(100, self._tick)

    def _hint(self, parent, text, row, padding):
        label = ttk.Label(parent, text=text, wraplength=680)
        label.grid(row=row, sticky="ew", pady=padding)
        self.wrapped.append(label)

    def _wrap(self, event):
        for label in self.wrapped:
            label.configure(wraplength=max(100, event.width - 84))

    def _file_row(self, parent, row, key, label, initial, kind):
        frame = ttk.Frame(parent)
        frame.grid(row=row, sticky="ew", pady=(0, 8))
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text=label).grid(row=0, column=0, sticky="w", pady=(0, 4))
        variable = tk.StringVar(value=initial if isinstance(initial, str) else "")
        self.fields[key] = variable
        entry = ttk.Entry(frame, textvariable=variable)
        entry.grid(row=1, column=0, sticky="ew")
        button = ttk.Button(frame, text="Choose folder…" if kind == "folder" else "Browse…",
                            command=lambda: self.browse(key, kind))
        button.grid(row=1, column=1, padx=(8, 0))
        self.inputs.extend((entry, button))

    def browse(self, key, kind):
        if self.phase not in ("stopped", "error"):
            return
        if kind == "folder":
            title = "Choose the downloaded update folder (for example EV6)" if key == "update" else "Choose the Windows runtime folder"
            selected = filedialog.askdirectory(parent=self.root, title=title, mustexist=True)
        elif kind == "save":
            selected = filedialog.asksaveasfilename(parent=self.root, title="Save a new emulator image",
                                                   defaultextension=".qcow2", initialfile="gen5w.qcow2",
                                                   filetypes=[("QEMU image", "*.qcow2")], confirmoverwrite=False)
        else:
            selected = filedialog.askopenfilename(parent=self.root, title="Choose " + key, filetypes=kind)
        if selected:
            self.fields[key].set(selected)
            if key == "update":
                self.credentials.set("")
                self.phase = "inspecting"
                self.status.set("Checking folder…")
                self.message.set("Reading package names and version information; no files are changed.")
                self._controls()
                include_maps = self.include_maps.get()
                self._work("inspect", lambda: inspect_update(Path(selected), include_maps=include_maps))

    def _load_key_folder(self, folder):
        self.credentials.set("")
        try:
            self.credentials.set(credentials_from_files(folder))
            self.message.set("Existing key files loaded for this build only. Choose the output image, then Build image.")
        except (OSError, ValueError) as error:
            self.message.set(f"Could not load key files: {error}")

    def load_keys(self):
        if self.phase not in ("stopped", "error"):
            return
        folder = filedialog.askdirectory(parent=self.root, title="Choose the folder containing image.dat and iv.dat", mustexist=True)
        if folder:
            self._load_key_folder(Path(folder))

    def _controls(self):
        if not hasattr(self, "start_button"):
            return
        idle = self.phase in ("stopped", "error")
        for widget in self.inputs:
            widget.configure(state="normal" if idle else "disabled")
        building_tab = self.tabs.select() == str(self.build_page)
        has_runtime = bool(self.fields["runtime"].get().strip())
        if building_tab:
            ready = idle and has_runtime and all(self.fields[key].get().strip() for key in ("update", "output")) and bool(self.credentials.get().strip())
        else:
            ready = idle and has_runtime and bool(self.fields["image"].get().strip())
        self.start_button.configure(text="Build image" if building_tab else "Start emulator", state="normal" if ready else "disabled")
        stoppable = (self.phase == "building" and not self.cancel_build.is_set()) or (self.phase in ("starting", "running") and not self.stop_pending)
        self.stop_button.configure(text="Cancel build" if self.phase == "building" else "Stop", state="normal" if stoppable else "disabled")
        nav_ready = self.phase == "running" and self.ev6.get() and not (self.nav_pending or self.vehicle_pending or self.stop_pending or self.close_pending)
        self.nav_button.configure(state="normal" if nav_ready else "disabled")
        vehicle_ready = self.phase == "running" and not (self.vehicle_pending or self.nav_pending or self.stop_pending or self.close_pending)
        self.apply_vehicle_button.configure(state="normal" if vehicle_ready else "disabled")
        has_log = self.emulator is not None and self.emulator.log_path is not None
        self.log_button.configure(state="normal" if has_log else "disabled")

    def _work(self, action, function):
        def run():
            try:
                self.events.put((action, function(), None))
            except Exception as error:
                self.events.put((action, None, str(error) or type(error).__name__))
        threading.Thread(target=run, name="gen5w-" + action, daemon=False).start()

    def start(self):
        if self.phase not in ("stopped", "error"):
            return
        if self.tabs.select() == str(self.build_page):
            self.build()
            return
        values = {key: variable.get().strip() for key, variable in self.fields.items()}
        if not values["image"] or not values["runtime"]:
            self.message.set("Choose an existing eMMC image and a Windows runtime folder first.")
            return
        image = Path(values["image"])
        if image.is_dir() or image.name.lower().endswith((".tar", ".zip", ".ver")):
            self.message.set("This is an update folder or archive, not an emulator image. Use Build from update folder and select the folder containing your download.")
            return
        try:
            self.emulator = Emulator(Path(values["runtime"]), self.state_dir)
        except (OSError, ValueError) as error:
            self.message.set(f"Check the runtime folder: {error}")
            return
        audio = self.audio.get()
        ev6 = self.ev6.get()
        gps = self.gps.get()
        adb = self.adb.get()
        gps_latitude, gps_longitude = 37.5665, 126.9780
        if gps:
            try:
                gps_latitude = float(self.gps_latitude.get().strip())
                gps_longitude = float(self.gps_longitude.get().strip())
            except ValueError:
                self.message.set("GPS latitude and longitude must be numbers.")
                return
        try:
            vehicle = self._vehicle_values()
        except ValueError as error:
            self.message.set(str(error))
            return
        self.phase = "starting"
        self.stop_pending = False
        self.status.set("Starting…")
        self.message.set("Preparing the writable overlay. First start can take longer; the window stays responsive.")
        self.progress.grid()
        self.progress.start(15)
        self._controls()
        self._work("start", lambda: self.emulator.start(image,
            rom=Path(values["rom"]) if values["rom"] else None,
            otp_seed=Path(values["otp"]) if values["otp"] else None, audio=audio, ev6=ev6,
            gps=gps, gps_latitude=gps_latitude, gps_longitude=gps_longitude, adb=adb,
            **vehicle))

    def tap_nav(self):
        if self.phase != "running" or not self.ev6.get() or self.nav_pending or self.stop_pending or self.close_pending:
            return
        self.nav_pending = True
        self.nav_emulator = self.emulator
        self.message.set("Queuing one physical NAV tap…")
        self._controls()
        self._work("nav", self.emulator.tap_nav)

    def _vehicle_values(self):
        try:
            battery_soc = int(self.battery_soc.get().strip(), 10)
            ev_range_km = int(self.ev_range_km.get().strip(), 10)
            ambient_c = int(self.ambient_c.get().strip(), 10)
            driver_temp_c = int(self.driver_temp_c.get().strip(), 10)
            passenger_temp_c = int(self.passenger_temp_c.get().strip(), 10)
        except ValueError as error:
            raise ValueError("Battery, range and climate values must be whole numbers.") from error
        if battery_soc < 5 or battery_soc > 100 or battery_soc % 5:
            raise ValueError("Battery SOC must be 5-100% in steps of 5.")
        if ev_range_km < 0 or ev_range_km > 999:
            raise ValueError("EV range must be between 0 and 999 km.")
        for name, value in (("Ambient", ambient_c), ("Driver", driver_temp_c),
                            ("Passenger", passenger_temp_c)):
            if value < 14 or value > 32:
                raise ValueError(f"{name} temperature must be between 14 and 32 C.")
        return {"battery_soc": battery_soc, "ev_range_km": ev_range_km,
                "ambient_c": ambient_c, "driver_temp_c": driver_temp_c,
                "passenger_temp_c": passenger_temp_c}

    def apply_vehicle(self):
        if self.phase != "running" or self.vehicle_pending or self.nav_pending or self.stop_pending or self.close_pending:
            return
        try:
            vehicle = self._vehicle_values()
        except ValueError as error:
            self.message.set(str(error))
            return
        self.vehicle_pending = True
        self.message.set("Sending battery and climate values to the diagnostic MICOM peer…")
        self._controls()
        self._work("vehicle", lambda: self.emulator.set_vehicle(**vehicle))

    def build(self):
        if self.phase not in ("stopped", "error"):
            return
        values = {key: variable.get().strip() for key, variable in self.fields.items()}
        credentials = self.credentials.get().strip()
        if not all(values[key] for key in ("update", "output", "runtime")) or not credentials:
            self.message.set("Choose the downloaded update folder, a new output image, the Windows runtime, and enter the package key:IV.")
            return
        include_maps = self.include_maps.get()
        self.cancel_build.clear()
        self.phase = "building"
        self.status.set("Building image…")
        self.message.set("Checking the package, credentials, tools and free space. The download stays read-only.")
        self.progress.grid()
        self.progress.start(15)
        self._controls()
        self._work("build", lambda: build_image(Path(values["update"]), Path(values["output"]), credentials,
            Path(values["runtime"]), include_maps=include_maps,
            sest_backup=Path(values["sest"]) if values["sest"] else None,
            progress=lambda text: self.events.put(("progress", text, None)), cancel=self.cancel_build))
        self.credentials.set("")

    def stop(self):
        if self.phase == "building":
            self.cancel_build.set()
            self.status.set("Cancelling build…")
            self.message.set("Stopping the current operation and removing unfinished output. Your download is unchanged.")
            self._controls()
        elif self.phase == "starting":
            self.stop_pending = True
            self.status.set("Stop requested")
            self.message.set("Finishing image preparation, then stopping.")
            self._controls()
        elif self.phase == "running":
            self.phase = "stopping"
            self.status.set("Stopping…")
            self.message.set("Closing QEMU and saving disk state. This does not shut down Android first.")
            self.progress.grid()
            self.progress.start(15)
            self._controls()
            self._work("stop", self.emulator.stop)

    def close(self):
        self.close_pending = True
        if self.phase in ("stopped", "error"):
            self.root.destroy()
        else:
            self.stop()

    def _save_choices(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_dir,
                                             prefix=".launcher-", delete=False) as stream:
                temporary = Path(stream.name)
                choices = {key: value.get() for key, value in self.fields.items()}
                choices["include_maps"] = self.include_maps.get()
                choices["audio"] = self.audio.get()
                choices["ev6"] = self.ev6.get()
                choices["gps"] = self.gps.get()
                choices["adb"] = self.adb.get()
                choices["gps_latitude"] = self.gps_latitude.get()
                choices["gps_longitude"] = self.gps_longitude.get()
                choices["battery_soc"] = self.battery_soc.get()
                choices["ev_range_km"] = self.ev_range_km.get()
                choices["ambient_c"] = self.ambient_c.get()
                choices["driver_temp_c"] = self.driver_temp_c.get()
                choices["passenger_temp_c"] = self.passenger_temp_c.get()
                json.dump(choices, stream, indent=2)
                stream.write("\n")
            os.replace(temporary, self.settings_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def open_log(self):
        if self.emulator is not None and self.emulator.log_path is not None:
            try:
                os.startfile(self.emulator.log_path)
            except OSError as error:
                self.message.set(f"Could not open the log: {error}")

    def _result(self, action, result, error):
        if action == "vehicle":
            self.vehicle_pending = False
            if self.phase == "running" and not (self.stop_pending or self.close_pending):
                self.message.set(f"Battery or climate update failed: {error}" if error else
                                 "Battery and climate values queued; guest display is not confirmed.")
                if not error:
                    try:
                        self._save_choices()
                    except OSError as save_error:
                        self.message.set(self.message.get() + f" Choices could not be saved: {save_error}")
            self._controls()
            return
        if action == "nav":
            self.nav_pending = False
            if self.phase == "running" and self.emulator is self.nav_emulator and not (self.stop_pending or self.close_pending):
                self.message.set(f"NAV tap failed: {error}" if error else
                                 "Physical NAV tap queued; guest handling is not confirmed. For installed NEMESIS, click NAV three times about 0.5 seconds apart.")
            self.nav_emulator = None
            self._controls()
            return
        self.progress.stop()
        self.progress.grid_remove()
        if error:
            running = self.emulator is not None and self.emulator.running
            self.phase = "running" if running else "error"
            self.status.set("Stop failed" if running else "Build cancelled" if action == "build" and self.cancel_build.is_set() else
                            "Build failed" if action == "build" else "Check folder" if action == "inspect" else "Could not start" if action == "start" else "Stopped with an error")
            self.message.set(error)
            self.close_pending = False if running else self.close_pending
            self.stop_pending = False
        elif action == "inspect":
            self.phase = "stopped"
            self.status.set("Ready to build")
            self.package_info.set(f"{result.model} · {result.version}")
            self.message.set("Update folder detected. Choose an output image and load your existing key files, or enter KEY:IV.")
            if any((result.system.parent / name).exists() for name in ("image.dat", "iv.dat")):
                self._load_key_folder(result.system.parent)
        elif action == "build":
            self.phase = "stopped"
            self.fields["image"].set(str(result))
            self.tabs.select(self.image_page)
            self.status.set("Image ready")
            self.message.set("Image built and checked. Click Start emulator to run it.")
        elif action == "start":
            self.phase = "running"
            self.status.set("Running")
            started = ("Android may still be booting. NEMESIS must already be installed (not in stock firmware): click NAV three times about 0.5 seconds apart."
                       if self.ev6.get() else
                       "QEMU is running in its own window. Android may still be booting.")
            if self.adb.get() and getattr(self.emulator, "adb_endpoint", None):
                started += f" USB ADB listener: {self.emulator.adb_endpoint}. Connect with adb connect; guest adbd is not started automatically."
            self.message.set(started)
            if self.stop_pending or self.close_pending:
                self.stop()
        else:
            self.phase = "stopped"
            self.status.set("Stopped")
            self.message.set("Emulator stopped. Saved disk changes will be used next time.")
        if not error and action in ("build", "start"):
            try:
                self._save_choices()
            except OSError as save_error:
                self.message.set(self.message.get() + f" Choices could not be saved: {save_error}")
        self._controls()

    def _tick(self):
        for _ in range(100):
            try:
                action, result, error = self.events.get_nowait()
            except queue.Empty:
                break
            if action == "progress":
                if not self.cancel_build.is_set():
                    self.message.set(result)
            else:
                self._result(action, result, error)
        if self.phase == "running":
            code = self.emulator.poll()
            if code is not None:
                self.phase = "stopped" if code == 0 else "error"
                self.status.set("Stopped" if code == 0 else "Emulator exited")
                self.message.set("Emulator window closed. Disk changes are saved." if code == 0 else
                                 f"QEMU exited with code {code}. Open the runtime log in Settings & logs for details.")
                self._controls()
        if self.close_pending and self.phase in ("stopped", "error"):
            self.root.destroy()
            return
        self.root.after(100, self._tick)


def main():
    root = tk.Tk()
    Launcher(root)
    root.mainloop()


if __name__ == "__main__":
    main()
