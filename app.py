import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import objc
import rumps
from AppKit import (
    NSAlertFirstButtonReturn,
    NSAlertThirdButtonReturn,
    NSApp,
    NSFont,
    NSFontWeightRegular,
    NSImage,
    NSImageLeft,
    NSImageSymbolConfiguration,
    NSSlider,
    NSTextField,
    NSView,
)
from Cocoa import NSAlert, NSComboBox, NSObject, NSPoint, NSRect, NSScreen, NSSize

DEBUGGING_MODE = True

# Ticks normally arrive ~1s apart. The tick timer doesn't fire while the menu
# or a dialog is open (or while the Mac sleeps), so a longer gap means the
# clock was intentionally paused: count only one tick's worth for it.
MAX_TICK_GAP = 2.0
# How often a running session is checkpointed to disk.
SESSION_CHECKPOINT_SECONDS = 15

# SMAppService.status values
SM_STATUS_ENABLED = 1
SM_STATUS_REQUIRES_APPROVAL = 2


class SliderDelegate(NSObject):
    """Delegate class for handling slider changes in timer duration dialog."""
    def init(self):
        self = objc.super(SliderDelegate, self).init()
        if self:
            self.label = None
        return self

    def setLabel_(self, label):
        """Set the label that should be updated when slider changes."""
        self.label = label

    def sliderChanged_(self, sender):
        minutes = int(sender.intValue())
        if self.label:
            self.label.setStringValue_(f"Current duration: {minutes} minutes")


def atomic_write_json(path: Path, obj) -> None:
    """Write JSON so a crash mid-write can never leave a half-written file."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main_app_service():
    """Return SMAppService.mainAppService() when running as a built .app, else None."""
    if not getattr(sys, "frozen", False):
        return None
    try:
        objc.loadBundle(
            "ServiceManagement", {},
            bundle_path="/System/Library/Frameworks/ServiceManagement.framework",
        )
        return objc.lookUpClass("SMAppService").mainAppService()
    except Exception as e:  # macOS < 13 or framework unavailable
        print(f"SMAppService unavailable: {e}")
        return None


class StopwatchApp(rumps.App):
    """
    A menu bar application that tracks time spent on various categories using both timer and stopwatch functionality.

    Features:
    - Start, pause, and reset either a countdown timer or a stopwatch (one session at a time).
    - In-progress sessions survive quitting, crashes, and restarts (restored paused).
    - Maintain categories for time entries.
    - Save entries with timestamps and categories to a JSON data file.
    - View statistics (daily, last 7 days, lifetime) for each category.
    - Option to start the app at login.
    - Manual data entry for custom timestamps and durations.
    """

    APP_SUPPORT_DIR = (
        Path.home() / "Library" / "Application Support" / "Deep Work Timer"
    )
    SETTINGS_FILENAME = "settings.json"
    DATA_FILENAME = "data_debug.json" if DEBUGGING_MODE else "data.json"
    SESSION_FILENAME = "session_debug.json" if DEBUGGING_MODE else "session.json"

    TIMER = "timer"
    STOPWATCH = "stopwatch"

    def __init__(self):
        super().__init__("Deep Work Timer", quit_button="Quit")

        # Initialize paths and data
        self.APP_SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.APP_SUPPORT_DIR / self.SETTINGS_FILENAME
        self.data_path = self.APP_SUPPORT_DIR / self.DATA_FILENAME
        self.session_path = self.APP_SUPPORT_DIR / self.SESSION_FILENAME
        self.data = {"categories": {}}
        self.start_at_startup = False
        self._idle_image = self._paused_image = None

        # Session state. mode is None (idle), TIMER, or STOPWATCH.
        # A session with a mode that isn't running is paused.
        self.timer_duration = 120 * 60  # seconds
        self.mode = None
        self.running = False
        self.elapsed = 0.0  # seconds of counted work in the current session
        self._last_tick = None
        self._last_checkpoint = 0.0
        self.ticker = rumps.Timer(self._tick, 1)

        self.original_callbacks = {
            "Start Timer": self.start_resume_timer,
            "Pause Timer": self.pause_timer,
            "Reset and Save Timer": self.reset_and_save_timer,
            "Change Timer Duration": self.change_timer_duration,
            "Start Stopwatch": self.start_resume_stopwatch,
            "Pause Stopwatch": self.pause_stopwatch,
            "Reset and Save Stopwatch": self.reset_and_save_stopwatch,
        }

        self.load_settings()
        self.load_data()
        self.load_session()

        self.build_menu()
        self.build_categories_menu()

        rumps.events.before_quit.register(self.save_session)
        rumps.events.on_sleep.register(self.save_session)

        # defer the initial menu update until after rumps finishes launching
        self._deferred_init = rumps.Timer(self._late_init, 0)
        self._deferred_init.start()

    # ------------------------------------------------------------------ #
    # Menu

    def build_menu(self):
        """Build the main menu structure."""
        settings_item = rumps.MenuItem("Settings")
        settings_item.add(rumps.MenuItem("Start at startup", callback=self.toggle_startup))
        settings_item.add(rumps.MenuItem("Add Category", callback=self.add_category))
        settings_item.add(rumps.MenuItem("Open Data File", callback=self.open_data_location))
        settings_item.add(rumps.MenuItem("Open Support Directory", callback=self.open_app_support_dir))
        settings_item.add(rumps.MenuItem("Reload Data File", callback=self.reload_data))

        self.menu = [
            rumps.MenuItem("Start Timer", callback=self.start_resume_timer),
            rumps.MenuItem("Pause Timer", callback=self.pause_timer),
            rumps.MenuItem("Reset and Save Timer", callback=self.reset_and_save_timer),
            rumps.MenuItem("Change Timer Duration", callback=self.change_timer_duration),
            None,
            rumps.MenuItem("Start Stopwatch", callback=self.start_resume_stopwatch),
            rumps.MenuItem("Pause Stopwatch", callback=self.pause_stopwatch),
            rumps.MenuItem("Reset and Save Stopwatch", callback=self.reset_and_save_stopwatch),
            None,
            rumps.MenuItem("Manual Entry", callback=self.add_entry),
            rumps.MenuItem("Statistics", callback=self.show_statistics),
            rumps.MenuItem("Categories"),
            None,
            settings_item,
        ]

        self.menu["Settings"]["Start at startup"].state = self.start_at_startup

    def build_categories_menu(self):
        """Rebuild the 'Categories' submenu based on self.data['categories']."""
        if "Categories" not in self.menu:
            self.menu.insert_after("Statistics", rumps.MenuItem("Categories"))

        categories_item = self.menu["Categories"]
        for key in list(categories_item.keys()):
            del categories_item[key]

        for cat in self.data["categories"].keys():
            cat_item = rumps.MenuItem(cat)
            cat_item.add(rumps.MenuItem("Delete Category", callback=partial(self.delete_category, cat)))
            categories_item.add(cat_item)

    def update_ui_states(self):
        """Enable/disable menu items for the current session state, and refresh the status item."""
        idle = self.mode is None
        timer_mode = self.mode == self.TIMER
        stopwatch_mode = self.mode == self.STOPWATCH
        enabled = {
            "Start Timer": (idle or timer_mode) and not self.running and self.timer_remaining() > 0,
            "Pause Timer": timer_mode and self.running,
            "Reset and Save Timer": timer_mode,
            "Change Timer Duration": idle,
            "Start Stopwatch": (idle or stopwatch_mode) and not self.running,
            "Pause Stopwatch": stopwatch_mode and self.running,
            "Reset and Save Stopwatch": stopwatch_mode,
        }
        for item, on in enabled.items():
            self.menu[item].set_callback(self.original_callbacks[item] if on else None)
        self.render_status()

    # ------------------------------------------------------------------ #
    # Status item (menu bar) rendering

    def _status_button(self):
        nsapp = getattr(self, "_nsapp", None)
        item = getattr(nsapp, "nsstatusitem", None) if nsapp is not None else None
        return item.button() if item is not None else None

    def _symbol(self, name: str, description: str):
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, description)
        if image is None:
            return None
        config = NSImageSymbolConfiguration.configurationWithPointSize_weight_(
            NSFont.menuBarFontOfSize_(0).pointSize(), NSFontWeightRegular
        )
        image = image.imageWithSymbolConfiguration_(config)
        image.setTemplate_(True)
        return image

    def render_status(self):
        """Idle: icon only. Running: time only. Paused: pause symbol + time."""
        button = self._status_button()
        if button is None:
            return
        if self.mode is None:
            button.setImage_(self._idle_image)
            button.setTitle_("" if self._idle_image is not None else "Deep Work")
        else:
            button.setImage_(None if self.running else self._paused_image)
            button.setTitle_(self.format_time(self.display_seconds()))

    def display_seconds(self) -> int:
        if self.mode == self.TIMER:
            return math.ceil(self.timer_remaining())
        return int(self.elapsed)

    def timer_remaining(self) -> float:
        return max(0.0, self.timer_duration - self.elapsed)

    # ------------------------------------------------------------------ #
    # Settings / data / session persistence

    def load_settings(self) -> None:
        """Load settings from JSON file."""
        try:
            with open(self.settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
            self.start_at_startup = settings.get("start_at_startup", False)
            self.timer_duration = settings.get("timer_minutes", 120) * 60
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    def save_settings(self) -> None:
        """Save settings to JSON file."""
        atomic_write_json(self.settings_path, {
            "start_at_startup": self.start_at_startup,
            "timer_minutes": self.timer_duration // 60,
        })

    def load_data(self) -> None:
        """Load data from JSON file, creating it if it doesn't exist."""
        if not self.data_path.exists():
            atomic_write_json(self.data_path, {"categories": {}})

        try:
            with open(self.data_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            # Keep the damaged file for recovery rather than overwriting it.
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            corrupt = self.data_path.with_name(f"{self.data_path.stem}.corrupt-{stamp}.json")
            shutil.move(self.data_path, corrupt)
            rumps.alert(
                "Data file could not be read",
                f"{e}\n\nThe damaged file was moved to:\n{corrupt}\n\n"
                "Starting with an empty data file. Recent backups are in the 'backup' folder.",
            )
            data = {"categories": {}}
            atomic_write_json(self.data_path, data)

        data.setdefault("categories", {})
        self.data = data
        self.validate_and_clean_data()

    def reload_data(self, _) -> None:
        """Reload data from the JSON file."""
        try:
            self.load_data()
            self.build_categories_menu()
            rumps.notification(
                "Settings",
                "Reload Complete",
                "The data file has been reloaded successfully.",
            )
        except Exception as e:
            rumps.alert(f"Error reloading data file: {e}")

    def save_data(self) -> None:
        """Save data to JSON file."""
        atomic_write_json(self.data_path, self.data)

    def save_session(self) -> None:
        """Persist the in-progress session (or clear it when idle)."""
        self._commit_tick()
        self._last_checkpoint = time.monotonic()
        try:
            if self.mode is None:
                self.session_path.unlink(missing_ok=True)
            else:
                atomic_write_json(self.session_path, {
                    "mode": self.mode,
                    "elapsed": self.elapsed,
                    "running": self.running,
                    "saved_at": datetime.now().isoformat(),
                })
        except OSError as e:
            print(f"Could not save session: {e}")

    def load_session(self) -> None:
        """Restore an unsaved session from a previous run. It always comes back paused."""
        try:
            with open(self.session_path, "r", encoding="utf-8") as f:
                s = json.load(f)
            mode, elapsed = s.get("mode"), float(s.get("elapsed", 0))
        except (FileNotFoundError, json.JSONDecodeError, AttributeError, TypeError, ValueError):
            return
        if mode in (self.TIMER, self.STOPWATCH) and elapsed > 0:
            self.mode = mode
            self.elapsed = elapsed
            self.running = False

    def validate_and_clean_data(self) -> None:
        """Validate and clean up data entries, removing any negative time values."""
        cleaned = False
        for category in list(self.data["categories"].keys()):
            original_count = len(self.data["categories"][category])
            self.data["categories"][category] = [
                entry for entry in self.data["categories"][category]
                if isinstance(entry.get("time"), (int, float)) and entry["time"] > 0
            ]
            new_count = len(self.data["categories"][category])
            if new_count < original_count:
                cleaned = True
                print(f"Cleaned {original_count - new_count} invalid entries from category '{category}'")

        if cleaned:
            self.save_data()
            print("Data file has been cleaned of invalid entries.")

    def open_data_location(self, _) -> None:
        """Open the data file location in Finder."""
        subprocess.run(["open", str(self.data_path)])

    def open_app_support_dir(self, _) -> None:
        """Open the Application Support directory in Finder."""
        subprocess.run(["open", str(self.APP_SUPPORT_DIR)])

    # ------------------------------------------------------------------ #
    # Ticking

    def _commit_tick(self) -> None:
        """Add the time since the last tick to elapsed (capped, see MAX_TICK_GAP)."""
        if not self.running or self._last_tick is None:
            return
        now = time.monotonic()
        gap = now - self._last_tick
        self._last_tick = now
        self.elapsed += gap if gap <= MAX_TICK_GAP else 1.0

    def _tick(self, _) -> None:
        self._commit_tick()
        if self.mode == self.TIMER and self.timer_remaining() <= 0:
            self._stop_running()
            self.elapsed = float(self.timer_duration)
            self.save_session()
            self.render_status()
            self._finish_session()
            return
        if time.monotonic() - self._last_checkpoint >= SESSION_CHECKPOINT_SECONDS:
            self.save_session()
        self.render_status()

    def _start_running(self, mode: str) -> None:
        self.mode = mode
        self.running = True
        self._last_tick = time.monotonic()
        self.ticker.start()
        self.save_session()
        self.update_ui_states()

    def _stop_running(self) -> None:
        self._commit_tick()
        self.running = False
        self._last_tick = None
        self.ticker.stop()
        self.save_session()

    def _reset_session(self) -> None:
        self.ticker.stop()
        self.mode = None
        self.running = False
        self.elapsed = 0.0
        self._last_tick = None
        self.save_session()
        self.update_ui_states()

    def _finish_session(self) -> None:
        """Pause, ask where to save, and reset only if saved or explicitly discarded."""
        if self.running:
            self._stop_running()
        self.update_ui_states()

        if self.elapsed < 1:
            self._reset_session()
            return

        outcome = self.prompt_save_session()
        if outcome in ("saved", "discarded"):
            self._reset_session()
        else:
            self.update_ui_states()  # stays paused

    # ------------------------------------------------------------------ #
    # Menu actions: timer / stopwatch

    def start_resume_timer(self, _):
        if not self.running and self.mode in (None, self.TIMER) and self.timer_remaining() > 0:
            self._start_running(self.TIMER)

    def pause_timer(self, _):
        if self.mode == self.TIMER and self.running:
            self._stop_running()
            self.update_ui_states()

    def reset_and_save_timer(self, _):
        if self.mode == self.TIMER:
            self._finish_session()

    def start_resume_stopwatch(self, _):
        if not self.running and self.mode in (None, self.STOPWATCH):
            self._start_running(self.STOPWATCH)

    def pause_stopwatch(self, _):
        if self.mode == self.STOPWATCH and self.running:
            self._stop_running()
            self.update_ui_states()

    def reset_and_save_stopwatch(self, _):
        if self.mode == self.STOPWATCH:
            self._finish_session()

    def change_timer_duration(self, _):
        """Change the default timer duration using a slider."""
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Timer Duration")
        alert.setInformativeText_("")
        alert.addButtonWithTitle_("OK")
        alert.addButtonWithTitle_("Cancel")

        container_view = NSView.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 60))
        )

        slider = NSSlider.alloc().initWithFrame_(
            NSRect(NSPoint(0, 30), NSSize(300, 24))
        )
        slider.setMinValue_(30)  # Start from 30 minutes
        slider.setMaxValue_(240)  # 4 hours max
        slider.setIntValue_(self.timer_duration // 60)

        # Set up 5-minute increments
        slider.setNumberOfTickMarks_(43)  # (240 - 30) minutes / 5 minutes = 42 tick marks + 1
        slider.setTickMarkPosition_(1)  # Show tick marks below the slider
        slider.setAllowsTickMarkValuesOnly_(True)  # Make it snap to tick marks

        label = NSTextField.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 24))
        )
        label.setStringValue_(f"Current duration: {self.timer_duration // 60} minutes")
        label.setEditable_(False)
        label.setBordered_(False)
        label.setBackgroundColor_(None)

        # Store delegate as instance variable to prevent garbage collection
        delegate = SliderDelegate.alloc().init()
        self._slider_delegate = delegate
        delegate.setLabel_(label)
        slider.setTarget_(delegate)
        slider.setAction_("sliderChanged:")

        container_view.addSubview_(slider)
        container_view.addSubview_(label)
        alert.setAccessoryView_(container_view)

        response = self._run_alert(alert)
        if response == NSAlertFirstButtonReturn:
            self.timer_duration = int(slider.intValue()) * 60
            self.save_settings()

        self._slider_delegate = None
        self.update_ui_states()

    # ------------------------------------------------------------------ #
    # Categories and entries

    def _category_combobox(self):
        combobox = NSComboBox.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 24))
        )
        categories = list(self.data["categories"].keys())
        if categories:
            combobox.addItemsWithObjectValues_(categories)
            combobox.selectItemAtIndex_(0)
        else:
            combobox.setPlaceholderString_("New category name")
        combobox.setCompletes_(True)
        return combobox

    def _resolve_category(self, name: str):
        """Return a valid category name, creating it after confirmation if it's new. None if declined."""
        name = (name or "").strip()
        if not name:
            rumps.alert("Please choose or type a category.")
            return None
        if name in self.data["categories"]:
            return name
        if not self.confirm(
            f"Create category “{name}”?",
            "That category doesn't exist yet.",
            "Create",
        ):
            return None
        self.data["categories"][name] = []
        self.save_data()
        self.build_categories_menu()
        return name

    def _append_entry(self, category: str, date: datetime, minutes: float) -> bool:
        entry = {"date": date.isoformat(), "time": minutes}
        self.data["categories"][category].append(entry)
        try:
            self.save_data()
        except OSError as e:
            self.data["categories"][category].pop()
            rumps.alert("Could not save", f"Writing the data file failed: {e}")
            return False
        return True

    def prompt_save_session(self) -> str:
        """Ask which category to save the session to. Returns 'saved', 'kept', or 'discarded'."""
        minutes = round(self.elapsed / 60, 2)
        label = "Timer" if self.mode == self.TIMER else "Stopwatch"

        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Save {self.format_time(int(self.elapsed))}?")
        alert.setInformativeText_(f"{label} session. Choose a category, or type a new one.")
        alert.addButtonWithTitle_("Save")
        keep = alert.addButtonWithTitle_("Keep Paused")
        keep.setKeyEquivalent_("\x1b")  # Esc keeps the session
        alert.addButtonWithTitle_("Discard…")
        combobox = self._category_combobox()
        alert.setAccessoryView_(combobox)
        alert.window().setInitialFirstResponder_(combobox)

        response = self._run_alert(alert)
        if response == NSAlertFirstButtonReturn:
            category = self._resolve_category(combobox.stringValue())
            if category and minutes > 0 and self._append_entry(category, datetime.now(), minutes):
                return "saved"
            return "kept"
        if response == NSAlertThirdButtonReturn:
            if self.confirm(
                f"Discard {self.format_time(int(self.elapsed))}?",
                "This session will not be saved. This can't be undone.",
                "Discard",
            ):
                return "discarded"
        return "kept"

    def delete_category(self, category_name, _) -> None:
        """Delete a category by name, after confirmation and a backup."""
        if category_name not in self.data["categories"]:
            return
        entries = self.data["categories"][category_name]
        total = sum(e.get("time", 0) for e in entries)
        if not self.confirm(
            f"Delete “{category_name}”?",
            f"{len(entries)} entries ({self.format_hours_minutes_seconds(total)}) will be removed. "
            "A backup of the data file is saved first.",
            "Delete",
        ):
            return

        backup_dir = self.APP_SUPPORT_DIR / "backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_path = backup_dir / f"data_backup_{timestamp}_{category_name}.json"
        shutil.copy(self.data_path, backup_path)

        del self.data["categories"][category_name]
        self.save_data()
        self.build_categories_menu()

    def add_category(self, _) -> None:
        """Prompt the user to add a new category."""
        name = self.get_text_input("Add Category", "Enter category name:")
        if name and name not in self.data["categories"]:
            self.data["categories"][name] = []
            self.save_data()
            self.build_categories_menu()
        elif name:
            rumps.alert("Category already exists.")

    def add_entry(self, _) -> None:
        """Prompt the user to add a manual time entry."""
        category_name = self.select_category()
        if not category_name:
            return

        date_value, time_minutes = self.get_date_time_input()
        if date_value is None or time_minutes is None:
            return

        self._append_entry(category_name, date_value, time_minutes)

    # ------------------------------------------------------------------ #
    # Statistics

    def show_statistics(self, _) -> None:
        """Show statistics with daily, last-7-days, and lifetime totals."""
        if not self.data["categories"]:
            rumps.alert("No categories available to show statistics.")
            return

        today = datetime.now().date()
        last_7_days_start = today - timedelta(days=6)

        per_category_stats = {}
        overall_daily = overall_last_7_days = overall_lifetime = 0

        for category, entries in self.data["categories"].items():
            daily = last_7_days = lifetime = 0

            for entry in entries:
                try:
                    entry_date = datetime.fromisoformat(entry["date"]).date()
                    time_spent = entry["time"]
                    lifetime += time_spent

                    if entry_date == today:
                        daily += time_spent
                    if last_7_days_start <= entry_date <= today:
                        last_7_days += time_spent
                except (KeyError, ValueError):
                    continue

            per_category_stats[category] = {
                "daily": daily,
                "last_7_days": last_7_days,
                "lifetime": lifetime,
            }

            overall_daily += daily
            overall_last_7_days += last_7_days
            overall_lifetime += lifetime

        stats = "Deep Work Statistics:\n\n"

        stats += f"Daily Total: {self.format_hours_minutes_seconds(overall_daily)}\n"
        for category, stats_dict in per_category_stats.items():
            if stats_dict["daily"] > 0:
                stats += f"  {category}: {self.format_hours_minutes_seconds(stats_dict['daily'])}\n"
        stats += "\n"

        stats += f"Last 7 days total: {self.format_hours_minutes_seconds(overall_last_7_days)}\n"
        for category, stats_dict in per_category_stats.items():
            if stats_dict["last_7_days"] > 0:
                stats += f"  {category}: {self.format_hours_minutes_seconds(stats_dict['last_7_days'])}\n"
        stats += "\n"

        stats += f"Lifetime Total: {self.format_hours_minutes_seconds(overall_lifetime)}\n"
        for category, stats_dict in per_category_stats.items():
            stats += f"  {category}: {self.format_hours_minutes_seconds(stats_dict['lifetime'])}\n"

        rumps.alert(stats)

    # ------------------------------------------------------------------ #
    # Formatting

    def format_time(self, seconds: int) -> str:
        """Format integer seconds as H:MM:SS."""
        hrs = seconds // 3600
        mins = (seconds % 3600) // 60
        secs = seconds % 60
        return f"{hrs}:{mins:02d}:{secs:02d}"

    def format_hours_minutes_seconds(self, minutes: float) -> str:
        """Format time in minutes as H:MM:SS."""
        return self.format_time(int(round(minutes * 60)))

    # ------------------------------------------------------------------ #
    # Start at login (SMAppService, macOS 13+)

    def toggle_startup(self, sender) -> None:
        """Toggle whether the app starts at login."""
        service = main_app_service()
        if service is None:
            rumps.alert(
                "Start at startup",
                "This only works from the built Deep Work Tracker.app (not when running app.py).",
            )
            return

        want = not sender.state
        if want:
            ok, err = service.registerAndReturnError_(None)
        else:
            ok, err = service.unregisterAndReturnError_(None)
        if not ok and err is not None:
            rumps.alert("Start at startup", f"macOS refused the change: {err.localizedDescription()}")

        self._sync_login_item_state(service, migrate=False)
        if service.status() == SM_STATUS_REQUIRES_APPROVAL:
            rumps.alert(
                "Approval needed",
                "Allow Deep Work Tracker under System Settings → General → Login Items.",
            )
            objc.lookUpClass("SMAppService").openSystemSettingsLoginItems()

    def _sync_login_item_state(self, service=None, migrate=True) -> None:
        """Reflect the real login-item status in the menu and settings."""
        service = service or main_app_service()
        if service is None:
            return
        status = service.status()
        if migrate and self.start_at_startup and status not in (SM_STATUS_ENABLED, SM_STATUS_REQUIRES_APPROVAL):
            # Setting was on from the old AppleScript-based login item: migrate it.
            service.registerAndReturnError_(None)
            status = service.status()
        self.start_at_startup = status in (SM_STATUS_ENABLED, SM_STATUS_REQUIRES_APPROVAL)
        self.menu["Settings"]["Start at startup"].state = self.start_at_startup
        self.save_settings()

    # ------------------------------------------------------------------ #
    # Dialogs

    def confirm(self, title: str, message: str, ok_title: str) -> bool:
        alert = NSAlert.alloc().init()
        alert.setMessageText_(title)
        alert.setInformativeText_(message)
        alert.addButtonWithTitle_(ok_title)
        alert.addButtonWithTitle_("Cancel")
        return self._run_alert(alert) == NSAlertFirstButtonReturn

    def get_text_input(self, title: str, message: str) -> str:
        """Prompt the user for text input."""
        alert = NSAlert.alloc().init()
        alert.setMessageText_(title)
        alert.setInformativeText_(message)
        alert.addButtonWithTitle_("OK")
        alert.addButtonWithTitle_("Cancel")

        textfield = NSTextField.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 24))
        )
        alert.setAccessoryView_(textfield)
        alert.window().setInitialFirstResponder_(textfield)

        if self._run_alert(alert) == NSAlertFirstButtonReturn:
            return textfield.stringValue().strip()
        return None

    def get_date_time_input(self):
        """Prompt the user for a date/time and a time duration in minutes."""
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Manual Entry")
        alert.setInformativeText_("Enter a date/time (MM/DD/YY HH:MM) and time in minutes:")
        alert.addButtonWithTitle_("OK")
        alert.addButtonWithTitle_("Cancel")

        container_view = NSView.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 60))
        )

        datetime_field = NSTextField.alloc().initWithFrame_(
            NSRect(NSPoint(0, 30), NSSize(300, 24))
        )
        datetime_field.setStringValue_(datetime.now().strftime("%m/%d/%y %H:%M"))

        time_field = NSTextField.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), NSSize(300, 24))
        )
        time_field.setPlaceholderString_("Time in minutes")

        container_view.addSubview_(time_field)
        container_view.addSubview_(datetime_field)
        alert.setAccessoryView_(container_view)
        alert.window().setInitialFirstResponder_(time_field)

        if self._run_alert(alert) != NSAlertFirstButtonReturn:
            return None, None

        datetime_str = datetime_field.stringValue().strip()
        time_str = time_field.stringValue().strip()

        try:
            date_value = datetime.strptime(datetime_str, "%m/%d/%y %H:%M")
        except ValueError:
            rumps.alert("Invalid date/time format. Please enter in MM/DD/YY HH:MM format.")
            return None, None

        try:
            time_minutes = float(time_str)
        except ValueError:
            rumps.alert("Invalid time in minutes. Please enter a numeric value.")
            return None, None
        if time_minutes <= 0:
            rumps.alert("Invalid input. Please enter a positive number for time in minutes.")
            return None, None
        if time_minutes > 1440:
            rumps.alert("Invalid input. Please enter a time less than 24 hours (1440 minutes).")
            return None, None
        return date_value, time_minutes

    def select_category(self):
        """Choose (or type a new) category. Returns a valid category name or None."""
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Select Category")
        alert.setInformativeText_("Choose a category, or type a new one.")
        alert.addButtonWithTitle_("OK")
        alert.addButtonWithTitle_("Cancel")
        combobox = self._category_combobox()
        alert.setAccessoryView_(combobox)
        alert.window().setInitialFirstResponder_(combobox)

        if self._run_alert(alert) == NSAlertFirstButtonReturn:
            return self._resolve_category(combobox.stringValue())
        return None

    def _run_alert(self, alert) -> int:
        """Show an alert in the top-right of the screen holding the menu bar item, and run it."""
        alert.layout()  # size the window to its real content first
        window = alert.window()
        screen = None
        button = self._status_button()
        if button is not None and button.window() is not None:
            screen = button.window().screen()
        screen = screen or NSScreen.mainScreen()
        if screen is not None:
            visible = screen.visibleFrame()
            size = window.frame().size
            margin = 12
            window.setFrameOrigin_(NSPoint(
                visible.origin.x + visible.size.width - size.width - margin,
                visible.origin.y + visible.size.height - size.height - margin,
            ))
        window.makeKeyAndOrderFront_(None)
        NSApp.activateIgnoringOtherApps_(True)
        return alert.runModal()

    # ------------------------------------------------------------------ #
    # one-shot timer: runs once, then stops itself

    def _late_init(self, t):
        t.stop()
        self._idle_image = self._symbol("timer", "Deep Work Timer")
        self._paused_image = self._symbol("pause.fill", "Paused")
        button = self._status_button()
        if button is not None:
            button.setImagePosition_(NSImageLeft)
            self._use_monospaced_digits(button)
        self._sync_login_item_state()
        self.update_ui_states()

    def _use_monospaced_digits(self, button) -> None:
        """Give every digit the same width so the title doesn't resize (and shift other icons) each tick."""
        size = NSFont.menuBarFontOfSize_(0).pointSize()
        button.setFont_(NSFont.monospacedDigitSystemFontOfSize_weight_(size, NSFontWeightRegular))


if __name__ == "__main__":
    app = StopwatchApp()
    app.run()
