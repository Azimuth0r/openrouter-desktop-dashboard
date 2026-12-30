import base64
import ctypes
import json
import os
import re
import sys
import tempfile
import tkinter as tk
from datetime import datetime, timedelta, timezone
from tkinter import messagebox, ttk

import requests
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

# ==========================================
# --- CONFIGURATION & CONSTANTS ---
# ==========================================
# Local config file holding accounts and their protected Management API keys.
CONFIG_FILE = "or_config.json"
CONFIG_VERSION = 2
DEFAULT_ACCOUNT_NAME = "Default"
# How often the dashboard automatically fetches new data (300s = 5 minutes)
REFRESH_INTERVAL_SECONDS = 300

CREDITS_URL = "https://openrouter.ai/api/v1/credits"
KEY_URL = "https://openrouter.ai/api/v1/key"
ANALYTICS_URL = "https://openrouter.ai/api/v1/analytics/query"

# Off-Windows fallback credential storage (see encrypt_secret/decrypt_secret).
KEYRING_SERVICE = "OpenRouterDesktopDashboard"
DPAPI_PREFIX = "dpapi:"
KEYRING_MARKER = "keyring"

# Custom color mapping to match OpenRouter's web UI.
# Add new models and their preferred hex colors here.
CUSTOM_MODEL_COLORS = {
    "GLM 5.2": "#d4a373",
    "Gemini 3.7 Flash": "#f4cc5d",
    "Claude Sonnet 5": "#457b9d",
    "GPT-5.6 Luna Pro": "#558b2f",
    "DeepSeek v4 Pro": "#8338ec",
    "Kimi K3": "#e63946",
    "Claude 4.6 Sonnet": "#d88c9a"
}

# Fallback colors used if a model is not found in CUSTOM_MODEL_COLORS
DEFAULT_PALETTE = [
    "#2a9d8f", "#e76f51", "#264653", "#e9c46a", "#f4a261",
    "#118ab2", "#06d6a0", "#ef476f", "#073b4c"
]
# ==========================================


# ==========================================
# --- SECURE KEY STORAGE ---
# ==========================================
class SecretStorageError(RuntimeError):
    """Raised when API keys cannot be stored or read securely on this system."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _dpapi_call(function_name, data):
    """Runs CryptProtectData or CryptUnprotectData against the current Windows user."""
    if sys.platform != "win32":
        raise SecretStorageError("Windows DPAPI is not available on this platform.")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    function = getattr(crypt32, function_name)
    function.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    function.restype = ctypes.c_int

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buffer = ctypes.create_string_buffer(data, len(data))
    in_blob = _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    out_blob = _DATA_BLOB()

    # 0x01 = CRYPTPROTECT_UI_FORBIDDEN: never show a UI prompt from the widget.
    ok = function(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob))
    if not ok:
        error = ctypes.get_last_error()
        raise SecretStorageError(f"{function_name} failed: {ctypes.FormatError(error)}")
    try:
        if not out_blob.pbData or not out_blob.cbData:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _get_keyring():
    try:
        import keyring
    except ImportError as exc:
        raise SecretStorageError(
            "Secure key storage requires Windows DPAPI (or the optional 'keyring' package "
            "when running from source on macOS/Linux)."
        ) from exc
    return keyring


def encrypt_secret(secret, account):
    """Protects an API key for storage. Windows: DPAPI. Elsewhere: OS keyring."""
    if sys.platform == "win32":
        protected = _dpapi_call("CryptProtectData", secret.encode("utf-8"))
        return DPAPI_PREFIX + base64.b64encode(protected).decode("ascii")
    keyring = _get_keyring()
    keyring.set_password(KEYRING_SERVICE, account, secret)
    return KEYRING_MARKER


def decrypt_secret(stored, account):
    """Decrypts a stored API key. Returns an empty string if it cannot be read."""
    stored = (stored or "").strip()
    if not stored:
        return ""
    if stored.startswith(DPAPI_PREFIX):
        protected = base64.b64decode(stored[len(DPAPI_PREFIX):])
        return _dpapi_call("CryptUnprotectData", protected).decode("utf-8")
    if stored == KEYRING_MARKER:
        keyring = _get_keyring()
        return keyring.get_password(KEYRING_SERVICE, account) or ""
    return ""


def is_protected_storage_value(stored):
    stored = (stored or "").strip()
    return stored.startswith(DPAPI_PREFIX) or stored == KEYRING_MARKER


def prefer_light_appearance(window):
    """macOS: pin a window to light aqua so the light theme stays legible in Dark Mode."""
    if sys.platform != "darwin":
        return
    try:
        # macOS needs an idled window before its appearance can be changed.
        window.update_idletasks()
        window.tk.call("tk::unsupported::MacWindowStyle", "appearance", window._w, "aqua")
    except Exception:
        pass


def delete_secret(stored, account):
    """Removes any platform-side secret (keyring) associated with an account."""
    if (stored or "").strip() != KEYRING_MARKER:
        return
    try:
        keyring = _get_keyring()
        keyring.delete_password(KEYRING_SERVICE, account)
    except Exception:
        pass


class AccountStore:
    """Named OpenRouter accounts with encrypted Management API keys on disk."""

    def __init__(self, path):
        self.path = path
        self.accounts = {}  # account name -> protected key string
        self.active = None
        self.load_error = None
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            self.load_error = f"Could not read {self.path}: {exc}"
            return
        if not isinstance(data, dict):
            return

        try:
            migrated = False
            accounts = data.get("accounts")
            if isinstance(accounts, dict):
                for name, entry in accounts.items():
                    raw = entry.get("api_key") if isinstance(entry, dict) else None
                    if not isinstance(raw, str) or not raw.strip():
                        continue
                    raw = raw.strip()
                    if is_protected_storage_value(raw):
                        self.accounts[name] = raw
                    else:
                        # Legacy plaintext value inside a v2-shaped file: protect it.
                        self.accounts[name] = encrypt_secret(raw, name)
                        migrated = True
                self.active = data.get("active_account")
            elif isinstance(data.get("api_key"), str) and data["api_key"].strip():
                # Version 1 file: {"api_key": "..."} stored in plaintext.
                name = DEFAULT_ACCOUNT_NAME
                self.accounts[name] = encrypt_secret(data["api_key"].strip(), name)
                self.active = name
                migrated = True

            if self.active not in self.accounts:
                self.active = next(iter(self.accounts), None)
            if migrated:
                self.save()
        except SecretStorageError as exc:
            self.accounts = {}
            self.active = None
            self.load_error = str(exc)

    def save(self):
        data = {
            "version": CONFIG_VERSION,
            "active_account": self.active,
            "accounts": {
                name: {"api_key": stored} for name, stored in self.accounts.items()
            },
        }
        directory = os.path.dirname(os.path.abspath(self.path))
        fd, tmp_path = tempfile.mkstemp(prefix="or_config.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def names(self):
        return list(self.accounts.keys())

    def get_key(self, name=None):
        name = name or self.active
        stored = self.accounts.get(name)
        if not stored:
            return ""
        try:
            return decrypt_secret(stored, name)
        except Exception:
            return ""

    def set_active(self, name):
        if name in self.accounts:
            self.active = name
            self.save()

    def save_account(self, selected, name, api_key):
        """Creates, updates, or renames an account and makes it active."""
        name = (name or "").strip()
        if not name:
            raise ValueError("Account name cannot be empty.")
        selected = (selected or "").strip() or None
        api_key = (api_key or "").strip()

        if selected and selected in self.accounts and selected != name:
            if name in self.accounts:
                raise ValueError(f"An account named '{name}' already exists.")
            old_stored = self.accounts[selected]
            if api_key:
                new_stored = encrypt_secret(api_key, name)
                delete_secret(old_stored, selected)
            else:
                old_secret = decrypt_secret(old_stored, selected)
                new_stored = encrypt_secret(old_secret, name)
                delete_secret(old_stored, selected)
            # Preserve the account's position in the list.
            self.accounts = {
                (name if existing == selected else existing): (new_stored if existing == selected else stored)
                for existing, stored in self.accounts.items()
            }
        elif selected and selected in self.accounts:
            if api_key:
                self.accounts[selected] = encrypt_secret(api_key, selected)
        else:
            if not api_key:
                raise ValueError("An API key is required for a new account.")
            self.accounts[name] = encrypt_secret(api_key, name)

        self.active = name
        self.save()

    def delete_account(self, name):
        if name not in self.accounts:
            return
        stored = self.accounts.pop(name)
        delete_secret(stored, name)
        if self.active == name:
            self.active = next(iter(self.accounts), None)
        self.save()


# ==========================================
# --- OPENROUTER API HELPERS ---
# ==========================================
def fetch_key_info(api_key):
    """Returns the /api/v1/key data dict for the key, or None if unavailable."""
    try:
        response = requests.get(KEY_URL, headers={"Authorization": f"Bearer {api_key}"}, timeout=5)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json().get("data")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def balance_from_key_info(data):
    """Returns the enforced spend cap reported for the key, or None if it has none."""
    budget = data.get("effective_budget")
    if isinstance(budget, dict) and budget.get("remaining_usd") is not None:
        return {"kind": "budget", "value": float(budget["remaining_usd"]), "label": "Budget"}
    remaining = data.get("limit_remaining")
    if remaining is not None:
        return {"kind": "budget", "value": float(remaining), "label": "Key limit"}
    return None


def fetch_balance(api_key):
    """
    Returns a balance descriptor dict:
      kind "credits"     -> account balance (total_credits - total_usage)
      kind "budget"      -> remaining key/workspace budget from /api/v1/key
      kind "payg"        -> no prepaid credit balance (pay-as-you-go)
      kind "invalid"     -> key rejected (HTTP 401)
      kind "unavailable" -> credits and key metadata both unavailable
      kind "error"       -> network/HTTP failure
    """
    try:
        response = requests.get(CREDITS_URL, headers={"Authorization": f"Bearer {api_key}"}, timeout=5)
    except requests.RequestException:
        return {"kind": "error"}

    if response.status_code == 401:
        return {"kind": "invalid"}

    if response.status_code == 200:
        try:
            data = response.json().get("data") or {}
        except ValueError:
            data = {}
        total_credits = data.get("total_credits")
        total_usage = data.get("total_usage")
        if total_credits is not None and total_usage is not None:
            balance = float(total_credits) - float(total_usage)
            return {"kind": "credits", "value": balance}
        # Null totals (PAYG or organization accounts): check key metadata for a budget.
        key_info = fetch_key_info(api_key)
        if key_info:
            cap = balance_from_key_info(key_info)
            if cap:
                return cap
        return {"kind": "payg"}

    # Workspace-scoped management keys get 403 from /credits even though analytics work.
    if response.status_code == 403:
        key_info = fetch_key_info(api_key)
        if key_info:
            cap = balance_from_key_info(key_info)
            if cap:
                return cap
        return {"kind": "unavailable"}

    return {"kind": "error"}


# ==========================================
# --- DESKTOP DASHBOARD ---
# ==========================================
class OpenRouterDashboard(tk.Tk):
    def __init__(self):
        super().__init__()
        prefer_light_appearance(self)

        # --- Window Configuration ---
        self.title("OR Usage & Balance")
        self.geometry("280x545")
        self.attributes("-topmost", True)  # Keeps the window floating above others
        self.configure(bg="#ffffff")

        # --- State Variables ---
        self.hours = list(range(-12, 1))  # X-axis data representing hours past (-12 to 0)
        self.models_data = {}            # Stores hourly cost arrays per model
        self.model_colors = {}           # Stores assigned colors per model
        self.countdown_job = None        # Tracks the Tkinter 'after' job for auto-refresh
        self.time_until_refresh = REFRESH_INTERVAL_SECONDS
        self.store = AccountStore(CONFIG_FILE)

        # --- Initialization ---
        self.setup_ui()
        self.refresh_account_selector()

        if self.store.load_error:
            messagebox.showwarning("Account storage", self.store.load_error, parent=self)

        # Check if the active account has a saved API key. If not, open settings immediately.
        if not self.get_api_key():
            self.status_label.config(text="Missing API Key", fg="#e63946")
            self.open_settings()
        else:
            self.refresh_data()  # Initial data fetch

    # ==========================================
    # --- ACCOUNT / SETTINGS MANAGEMENT ---
    # ==========================================
    def get_api_key(self):
        """Returns the active account's Management API key."""
        return self.store.get_key()

    def update_title(self):
        name = self.store.active
        self.title(f"OR Usage & Balance - {name}" if name else "OR Usage & Balance")

    def refresh_account_selector(self):
        """Syncs the header's account dropdown with the store."""
        names = self.store.names()
        self.account_combo["values"] = names
        active = self.store.active or ""
        if active not in names:
            active = names[0] if names else ""
        self.account_var.set(active)
        self.update_title()

    def on_account_selected(self, _event=None):
        name = self.account_var.get().strip()
        if not name or name == self.store.active or name not in self.store.accounts:
            return
        try:
            self.store.set_active(name)
        except Exception as exc:
            messagebox.showwarning("Warning", str(exc), parent=self)
            self.refresh_account_selector()
            return
        self.update_title()
        # Clear the previous account's spend data while the new account loads.
        self.models_data = {}
        self.model_colors = {}
        self.time_until_refresh = REFRESH_INTERVAL_SECONDS
        self.refresh_data()

    def open_settings(self):
        """Opens a modal manager for adding, renaming, removing, and switching accounts."""
        settings_win = tk.Toplevel(self)
        prefer_light_appearance(settings_win)
        settings_win.title("Accounts")
        settings_win.geometry("380x250")
        settings_win.attributes("-topmost", True)
        settings_win.configure(bg="#f4f4f5")
        settings_win.grab_set()  # Forces all user interaction to this window until closed
        settings_win.resizable(False, False)

        form = tk.Frame(settings_win, bg="#f4f4f5")
        form.pack(fill="x", padx=16, pady=(14, 4))
        form.grid_columnconfigure(1, weight=1)

        names = self.store.names()

        tk.Label(form, text="Saved accounts:", bg="#f4f4f5", fg="#333333", font=("Segoe UI", 9)).grid(row=0, column=0, sticky="w", pady=(0, 8))
        account_select_var = tk.StringVar(value=self.store.active or (names[0] if names else ""))
        account_select = ttk.Combobox(
            form, textvariable=account_select_var, values=names, state="readonly", width=20
        )
        account_select.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(0, 8))

        tk.Label(form, text="Account name:", bg="#f4f4f5", fg="#333333", font=("Segoe UI", 9)).grid(row=1, column=0, sticky="w", pady=(0, 8))
        name_var = tk.StringVar()
        name_entry = tk.Entry(form, textvariable=name_var, width=24, bg="#ffffff", fg="#333333", insertbackground="#333333")
        name_entry.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(0, 8))

        tk.Label(form, text="Management API key:", bg="#f4f4f5", fg="#333333", font=("Segoe UI", 9)).grid(row=2, column=0, sticky="w", pady=(0, 4))
        key_var = tk.StringVar()
        tk.Entry(form, textvariable=key_var, width=24, show="*", bg="#ffffff", fg="#333333", insertbackground="#333333").grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(0, 4))

        tk.Label(
            form, text="Leave the key blank to keep the saved key.", bg="#f4f4f5",
            fg="#888888", font=("Segoe UI", 8)
        ).grid(row=3, column=0, columnspan=2, sticky="w")

        def load_account_fields(name):
            name_var.set(name or "")
            key_var.set("")

        if account_select_var.get():
            load_account_fields(account_select_var.get())

        def on_select(_event=None):
            load_account_fields(account_select_var.get())

        account_select.bind("<<ComboboxSelected>>", on_select)

        def start_new():
            account_select_var.set("")
            name_var.set("")
            key_var.set("")
            name_entry.focus_set()

        def save_and_close():
            selected = account_select_var.get().strip() or None
            try:
                self.store.save_account(selected, name_var.get(), key_var.get())
            except (ValueError, SecretStorageError) as exc:
                messagebox.showwarning("Warning", str(exc), parent=settings_win)
                return
            except Exception as exc:
                messagebox.showwarning("Warning", f"Could not save account: {exc}", parent=settings_win)
                return
            settings_win.destroy()
            self.refresh_account_selector()
            self.models_data = {}
            self.model_colors = {}
            self.time_until_refresh = REFRESH_INTERVAL_SECONDS
            self.refresh_data()

        def delete_selected():
            selected = account_select_var.get().strip()
            if not selected:
                messagebox.showinfo("Delete Account", "Select an account first.", parent=settings_win)
                return
            if not messagebox.askyesno(
                "Delete Account", f"Delete account '{selected}' and its stored API key?", parent=settings_win
            ):
                return
            try:
                self.store.delete_account(selected)
            except Exception as exc:
                messagebox.showwarning("Warning", f"Could not delete account: {exc}", parent=settings_win)
                return
            remaining = self.store.names()
            account_select["values"] = remaining
            next_name = self.store.active or (remaining[0] if remaining else "")
            account_select_var.set(next_name)
            load_account_fields(next_name)
            self.refresh_account_selector()
            if next_name:
                self.models_data = {}
                self.model_colors = {}
                self.time_until_refresh = REFRESH_INTERVAL_SECONDS
                self.refresh_data()
            else:
                self.models_data = {}
                self.model_colors = {}
                self.draw_graph()
                self.update_table()
                self.balance_label.config(text="Balance: --", fg="#888888")
                self.status_label.config(text="No accounts", fg="#e63946")

        buttons = tk.Frame(settings_win, bg="#f4f4f5")
        buttons.pack(fill="x", padx=16, pady=(8, 0))
        tk.Button(buttons, text="New", command=start_new, bg="#e4e4e7", fg="#333333", font=("Segoe UI", 8), relief="flat").pack(side="left")
        tk.Button(buttons, text="Delete", command=delete_selected, bg="#e4e4e7", fg="#b91c1c", font=("Segoe UI", 8), relief="flat").pack(side="left", padx=(6, 0))
        tk.Button(buttons, text="Save & Refresh", command=save_and_close, bg="#3b82f6", fg="white", font=("Segoe UI", 8, "bold"), relief="flat").pack(side="right")
        tk.Button(buttons, text="Cancel", command=settings_win.destroy, bg="#e4e4e7", fg="#333333", font=("Segoe UI", 8), relief="flat").pack(side="right", padx=(0, 6))

    # ==========================================
    # --- UTILITIES ---
    # ==========================================
    def format_model_name(self, slug):
        """
        Parses raw OpenRouter model slugs (e.g., 'anthropic/claude-5-sonnet')
        into cleaner display names for the UI.
        """
        slug_lower = slug.lower()
        if "glm-5.2" in slug_lower: return "GLM 5.2"
        elif "gemini-3.7-flash" in slug_lower: return "Gemini 3.7 Flash"
        elif "claude-sonnet-5" in slug_lower or "claude-5-sonnet" in slug_lower: return "Claude Sonnet 5"
        elif "claude-4.6-sonnet" in slug_lower: return "Claude 4.6 Sonnet"
        elif "gpt-5.6-luna" in slug_lower: return "GPT-5.6 Luna Pro"
        elif "deepseek-v4-pro" in slug_lower: return "DeepSeek v4 Pro"
        elif "kimi-k3" in slug_lower: return "Kimi K3"

        # Fallback: Strip vendor name and trailing date tags
        name = slug.split('/')[-1]
        name = re.sub(r'-\d{8}$', '', name)
        return name.replace('-', ' ').title()

    # ==========================================
    # --- UI SETUP ---
    # ==========================================
    def setup_ui(self):
        """Builds all the static frames, labels, and the Matplotlib canvas."""

        # 1. Header Area (Live Spend & Balance)
        self.header_frame = tk.Frame(self, bg="#ffffff")
        self.header_frame.pack(fill="x", padx=16, pady=(10, 0))
        tk.Label(self.header_frame, text="Live Spend", bg="#ffffff", font=("Segoe UI", 10, "bold"), fg="#333333").pack(side="left")

        self.balance_label = tk.Label(self.header_frame, text="Balance: $--.--", bg="#ffffff", font=("Segoe UI", 9, "bold"), fg="#2a9d8f")
        self.balance_label.pack(side="right")

        # 1b. Account Switcher
        self.account_frame = tk.Frame(self, bg="#ffffff")
        self.account_frame.pack(fill="x", padx=16, pady=(6, 0))
        tk.Label(self.account_frame, text="Account", bg="#ffffff", font=("Segoe UI", 8), fg="#777777").pack(side="left")
        self.account_var = tk.StringVar()
        self.account_combo = ttk.Combobox(
            self.account_frame, textvariable=self.account_var, state="readonly", width=22
        )
        self.account_combo.pack(side="left", padx=(6, 0))
        self.account_combo.bind("<<ComboboxSelected>>", self.on_account_selected)

        # 2. Graph Area (Matplotlib)
        self.fig = Figure(figsize=(2.6, 1.8), dpi=100)
        self.fig.patch.set_facecolor('#ffffff')
        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor('#ffffff')

        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill="x", pady=(5, 0), padx=8)

        # 3. Table Area (To be populated dynamically later)
        self.table_frame = tk.Frame(self, bg="#ffffff")
        self.table_frame.pack(fill="both", expand=True, padx=16, pady=5)

        # 4. Bottom Controls Area (Buttons & Status)
        self.controls_frame = tk.Frame(self, bg="#ffffff")
        self.controls_frame.pack(fill="x", side="bottom", pady=10, padx=16)

        self.refresh_btn = tk.Button(
            self.controls_frame, text="Refresh Now", command=self.manual_refresh,
            bg="#f4f4f5", fg="#333333", font=("Segoe UI", 8), relief="groove", cursor="hand2"
        )
        self.refresh_btn.pack(side="left")

        self.settings_btn = tk.Button(
            self.controls_frame, text="⚙", command=self.open_settings,
            bg="#f4f4f5", fg="#333333", font=("Segoe UI", 8), relief="groove", cursor="hand2"
        )
        self.settings_btn.pack(side="left", padx=(5, 0))

        self.status_label = tk.Label(
            self.controls_frame, text="Starting...", bg="#ffffff", fg="#888888", font=("Segoe UI", 8)
        )
        self.status_label.pack(side="right")

    # ==========================================
    # --- API DATA FETCHING ---
    # ==========================================
    def fetch_live_data(self):
        """Fetches hourly cost analytics for the active account over the past 12 hours."""
        api_key = self.get_api_key()
        if not api_key:
            return {}, {"kind": "missing"}

        # Fetch balance concurrently
        balance = fetch_balance(api_key)

        # Calculate time range bounds (UTC)
        now = datetime.now(timezone.utc)
        start_time = now - timedelta(hours=12)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        payload = {
            "metrics": ["total_usage"],
            "dimensions": ["model"],
            "granularity": "hour",
            "time_range": {
                "start": start_time.strftime("%Y-%m-%dT%H:00:00Z"),
                "end": now.strftime("%Y-%m-%dT%H:59:59Z")
            }
        }

        parsed_data = {}
        try:
            response = requests.post(ANALYTICS_URL, headers=headers, json=payload, timeout=8)
            # Handle invalid API key specifically
            if response.status_code == 401:
                return {}, {"kind": "invalid"}

            response.raise_for_status()
            raw = response.json()

            # OpenRouter wraps the payload in an extra 'data' dictionary
            records = raw.get('data', {}).get('data', [])
            current_hour_utc = now.replace(minute=0, second=0, microsecond=0)

            # Sort the records into hourly buckets mapping to -12 to 0 on the graph
            for entry in records:
                raw_model = entry.get('model', 'Unknown')
                display_model = self.format_model_name(raw_model)

                # Initialize an array of 13 zeros (for hours -12 through 0)
                if display_model not in parsed_data:
                    parsed_data[display_model] = [0.0] * 13

                cost = float(entry.get('total_usage', 0.0))
                date_str = entry.get('date__hour')

                if date_str:
                    try:
                        # Find the time difference between the log and right now
                        entry_dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        hour_diff = int((entry_dt - current_hour_utc).total_seconds() // 3600)

                        # Apply to the correct array index (index 12 is hour 0)
                        index = 12 + hour_diff
                        if 0 <= index <= 12:
                            parsed_data[display_model][index] += cost
                    except Exception:
                        parsed_data[display_model][-1] += cost
                else:
                    parsed_data[display_model][-1] += cost

            return parsed_data, balance
        except Exception as e:
            print(f"Fetch error: {e}")
            return {}, balance

    def update_balance_label(self, balance):
        """Renders the balance/credit descriptor returned by fetch_balance."""
        def fmt(value):
            return f"-${abs(value):.2f}" if value < 0 else f"${value:.2f}"

        kind = balance.get("kind")
        if kind == "credits":
            self.balance_label.config(text=f"Balance: {fmt(balance['value'])}", fg="#2a9d8f")
        elif kind == "budget":
            value = float(balance.get("value", 0.0))
            label = balance.get("label", "Budget")
            self.balance_label.config(text=f"{label}: {fmt(value)}", fg="#2a9d8f" if value > 0 else "#e63946")
        elif kind == "payg":
            self.balance_label.config(text="Balance: PAYG", fg="#e63946")
        elif kind == "invalid":
            self.balance_label.config(text="Invalid API Key", fg="#e63946")
        elif kind == "missing":
            self.balance_label.config(text="Balance: --", fg="#888888")
        elif kind == "unavailable":
            self.balance_label.config(text="Balance: n/a", fg="#888888")
        else:
            self.balance_label.config(text="Balance: Error", fg="#888888")

    # ==========================================
    # --- REFRESH & TICK LOGIC ---
    # ==========================================
    def manual_refresh(self):
        """Triggered by the Refresh button. Resets the timer and updates."""
        if not self.get_api_key():
            self.open_settings()
            return
        self.time_until_refresh = REFRESH_INTERVAL_SECONDS
        self.refresh_data()

    def refresh_data(self):
        """The main execution loop for fetching and drawing new data."""
        # Cancel any pending loop so we don't end up with multiple timers firing
        if self.countdown_job is not None:
            self.after_cancel(self.countdown_job)

        self.status_label.config(text="Fetching...", fg="#888888")
        self.update_idletasks()  # Force UI update before the blocking network call

        data, balance = self.fetch_live_data()

        # 1. Update Balance UI
        self.update_balance_label(balance)

        # 2. Process Graph Data and Assign Colors
        if data:
            self.models_data = data
            self.model_colors = {}
            fallback_index = 0

            # Map known models to custom colors, assign default colors to unknowns
            for model in self.models_data.keys():
                if model in CUSTOM_MODEL_COLORS:
                    self.model_colors[model] = CUSTOM_MODEL_COLORS[model]
                else:
                    self.model_colors[model] = DEFAULT_PALETTE[fallback_index % len(DEFAULT_PALETTE)]
                    fallback_index += 1

        # 3. Redraw the GUI components
        self.draw_graph()
        self.update_table()

        # 4. Restart the countdown
        self.time_until_refresh = REFRESH_INTERVAL_SECONDS
        self.tick_countdown()

    def tick_countdown(self):
        """Updates the countdown text every second."""
        if self.time_until_refresh <= 0:
            self.refresh_data()
            return

        mins, secs = divmod(self.time_until_refresh, 60)
        self.status_label.config(text=f"Update in {mins:02d}:{secs:02d}", fg="#888888")

        self.time_until_refresh -= 1
        # Schedule this function to run again in 1000 milliseconds
        self.countdown_job = self.after(1000, self.tick_countdown)

    # ==========================================
    # --- DRAWING / RENDERING ---
    # ==========================================
    def update_table(self):
        """Clears and rebuilds the bottom list of models and their costs."""
        # Clear existing rows
        for widget in self.table_frame.winfo_children():
            widget.destroy()

        # Calculate total cost per model and filter out $0.00 entries
        model_totals = [
            (model, sum(vals))
            for model, vals in self.models_data.items()
            if sum(vals) > 0.0001
        ]
        # Sort highest spend to lowest
        model_totals.sort(key=lambda x: x[1], reverse=True)
        grand_total = sum(t[1] for t in model_totals)

        # Build Table Rows
        for i, (model, total) in enumerate(model_totals):
            color = self.model_colors.get(model, "#888888")

            # Vertical color strip
            tk.Label(self.table_frame, bg=color, width=1, font=("Arial", 6)).grid(row=i, column=0, pady=3, sticky="nsw")
            # Model Name
            tk.Label(self.table_frame, text=model, bg="#ffffff", font=("Segoe UI", 9)).grid(row=i, column=1, sticky="w", padx=(6, 0))
            # Cost (Dynamically formats 3 decimal places for micro-transactions)
            cost_str = f"${total:.3f}" if total < 1.0 else f"${total:.2f}"
            tk.Label(self.table_frame, text=cost_str, bg="#ffffff", font=("Segoe UI", 9)).grid(row=i, column=2, sticky="e")

            # Ensure the middle column stretches so numbers align to the right
            self.table_frame.grid_columnconfigure(1, weight=1)

        row_offset = len(model_totals)

        # Bottom Divider and Grand Total
        ttk.Separator(self.table_frame, orient="horizontal").grid(
            row=row_offset, column=0, columnspan=3, sticky="ew", pady=8
        )
        tk.Label(self.table_frame, text="Total", bg="#ffffff", font=("Segoe UI", 9, "bold")).grid(
            row=row_offset + 1, column=1, sticky="w", padx=(6, 0)
        )
        tk.Label(self.table_frame, text=f"${grand_total:.2f}", bg="#ffffff", font=("Segoe UI", 10, "bold")).grid(
            row=row_offset + 1, column=2, sticky="e"
        )

    def draw_graph(self):
        """Clears and rebuilds the Matplotlib stacked bar chart."""
        self.ax.clear()

        # Keeps track of the cumulative height of each bar segment for stacking
        bottoms = [0.0] * len(self.hours)

        for model, values in self.models_data.items():
            color = self.model_colors.get(model, "#888888")
            self.ax.bar(
                self.hours, values, bottom=bottoms,
                color=color, width=0.35, edgecolor='none'
            )
            # Add current model's values to bottoms to push the next model up
            bottoms = [b + v for b, v in zip(bottoms, values)]

        # Clean up X-axis to only show relevant hour milestones
        self.ax.set_xticks([-12, -9, -6, -3, 0])
        self.ax.set_xlim(-12.5, 0.5)
        self.ax.tick_params(colors='#777777', labelsize=8, length=0)

        # Format Y-axis as currency
        self.ax.yaxis.set_major_formatter('${x:1.1f}')
        self.ax.tick_params(axis='y', colors='#777777', labelsize=8, length=0)

        # Draw background dashed gridlines
        self.ax.grid(True, axis='both', linestyle='--', alpha=0.35, color='#dddddd')
        self.ax.set_axisbelow(True)  # Force gridlines behind the bars

        # Remove the black box outline from the chart
        for spine in self.ax.spines.values():
            spine.set_visible(False)

        # Apply layout and render to canvas
        self.fig.tight_layout(pad=0.8)
        self.canvas.draw()


# --- ENTRY POINT ---
if __name__ == "__main__":
    app = OpenRouterDashboard()
    app.mainloop()
