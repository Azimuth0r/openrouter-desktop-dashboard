# OpenRouter Desktop Dashboard
<p align="center">
  <img src="screenshot.png" alt="OpenRouter Dashboard Preview" width="320" />
</p>
A sleek, borderless floating widget built in Python that tracks your live OpenRouter API spend, credit balance, and model usage directly on your desktop. 

## Features
* **Always on Top:** Stays pinned above other windows for easy monitoring.
* **Live Analytics:** Connects to OpenRouter's Analytics API to show usage over the last 12 hours.
* **Auto-Refresh:** Automatically fetches new data and updates the UI every 5 minutes.
* **Balance Tracking:** Displays your live credit balance or Pay-As-You-Go status. Organization and workspace-scoped accounts that cannot read the account credit balance show their remaining key or workspace budget instead.
* **Multiple Accounts:** Save any number of named accounts (for example, Personal and Business) and switch between them from the dropdown in the header.
* **Protected Key Storage:** Management API keys are encrypted with Windows DPAPI before being written to disk; they are never stored in plaintext.
* **Custom Colors:** Easily map your favorite OpenRouter models to specific colors in the graph.

## How to Download and Run (Windows)
You do not need Python installed to run this dashboard. 
1. Go to the **Actions** tab at the top of this repository.
2. Click the latest successful build under "Build Windows EXE".
3. Scroll down to the **Artifacts** section and download the `OpenRouter-Dashboard` file.
4. Extract the `.exe` and place it anywhere on your computer.

## Setup & Configuration
When you launch the application for the first time, it will prompt you for an API key.
1. Log into your OpenRouter account and go to **Settings > Management API Keys**.
2. Generate a new key. *(Note: Standard inference keys will not work, it must be a Management key to read analytics).*
3. Click the **⚙ (Settings)** button on the widget, give the account a name, paste your key, and click **Save & Refresh**.

**Managing multiple accounts:** Open the **⚙ (Settings)** dialog to add a new account, rename an existing one, replace its key, or delete it. The header dropdown switches the active account; the widget remembers the last selected account and reloads its data immediately.

**How keys are stored:** Account names and active selection live in a small `or_config.json` file next to the application. On Windows each API key is encrypted with DPAPI (tied to your Windows user account) before it is written to that file, so the key cannot be read on another machine or by another user. Upgrading from an older version that stored a plaintext key converts the existing `or_config.json` to the new format automatically on first launch. When running from source on macOS or Linux, install the optional `keyring` package (`pip install keyring`) so keys are kept in the system keyring instead.

**Balance display:** Personal accounts show the prepaid balance (`total_credits - total_usage`) or `PAYG`. Organization and workspace-scoped keys cannot read the account credit endpoint (OpenRouter returns `403`), so the widget queries `/api/v1/key` and shows the remaining workspace/key budget, such as `Budget: $17.50` or `Key limit: $74.50`. If the key has no budget configured, it shows `Balance: n/a`.

## Running from Source (For Developers)
If you prefer to run the Python script directly or modify the code:
1. Clone this repository.
2. Install the requirements: `pip install -r requirements.txt` (on macOS/Linux, also `pip install keyring` so API keys are stored securely).
3. Run the application: `python or_dashboard.py`

**macOS notes:** the widget needs Python with Tk 8.6 or newer. The Command Line Tools Python 3.9 ships with the older Tk 8.5, which does not render correctly in Dark Mode (labels and fields can appear blank); use a python.org installer or a Homebrew/conda Python with Tk 8.6+. On macOS the window is pinned to the light appearance so the light theme stays legible, and API keys are stored in the login Keychain via `keyring`.

## Customizing Model Colors
If you want the dashboard to perfectly match the colors in your OpenRouter web portal, simply open `or_dashboard.py` in a text editor and update the hex codes in the `CUSTOM_MODEL_COLORS` dictionary before running or compiling the script.

## License
Distributed under the MIT License. See `LICENSE` for more information.
