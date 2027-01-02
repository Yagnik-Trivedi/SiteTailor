# Setup help

After installing SiteTailor, run `sitetailor doctor` from the project folder. It lists what is missing and the command that fixes it.

## Windows (PowerShell)

```powershell
git clone https://github.com/Yagnik-Trivedi/SiteTailor.git sitetailor
cd sitetailor
py -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
npm ci --prefix tools/node
sitetailor doctor
sitetailor studio
```

- **"running scripts is disabled on this system"**: run `Set-ExecutionPolicy -Scope Process RemoteSigned`, then activate again. It lasts until you close the window.
- **Python 3.14: "langgraph depends on xxhash ... no matching distributions"**: use Python 3.12 or 3.13, or install a matching `xxhash` wheel first.

## Mac and Linux

Install Git, Python 3.11 or newer (with `venv`) and Node.js 22.23.4 or newer with npm. On Ubuntu or Debian, install `python3-venv` if creating the virtual environment fails with an `ensurepip` error.

```bash
git clone https://github.com/Yagnik-Trivedi/SiteTailor.git sitetailor
cd sitetailor
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
npm ci --prefix tools/node
sitetailor doctor
```

If `doctor` reports that the browser for the checks is missing, install Chromium with `playwright install chromium`. On Linux, if it also reports missing system libraries, use `playwright install --with-deps chromium` to install them. Installing system libraries may prompt for administrator access. Run `sitetailor doctor` again and check that all items under **For the demo** are ready. Ollama is only needed when you build a site from your own brief.

```bash
sitetailor studio
```

Open `http://127.0.0.1:8765` if your browser does not open automatically, then select **Try the demo bakery**. From a headless terminal, run `sitetailor demo` instead. The first build downloads the site template's npm packages.

## Common problems

| You see | Do this |
|---|---|
| `sitetailor: command not found` | Activate the environment again (the `activate` line above) |
| `browser for the checks` is missing in `doctor` | `playwright install chromium`. On Linux, use `playwright install --with-deps chromium` if browser system libraries are missing |
| "The site could not be built" | Usually the connection dropped while packages were downloading. Check it and press Try again |
| "The studio could not open on port 8765" | It may be open already. Otherwise: `sitetailor studio --port 8766` |
| The first site is slow | The first run downloads the website packages |
| Every answer takes minutes | The model runs on the processor. `ollama ps` shows whether it uses the graphics card. On a laptop, plug in the charger and restart Ollama |

## Settings

Set these in your terminal. No `.env` file is read; [.env.example](../.env.example) lists them all.

- `SITETAILOR_MODEL`: one Ollama model for everything, for example `qwen3.5:4b`
- `SITETAILOR_WORKSPACES`: where sites in progress are kept (default: `workspaces`)
- `SITETAILOR_GITHUB_CLIENT_ID`: client ID of a GitHub App with device flow on, for the optional sign-in in the studio. The sign-in is kept in Windows Credential Manager, the macOS Keychain, or on Linux the Secret Service (such as GNOME Keyring) or KWallet; without one of these it lasts only until the studio closes. On macOS, other scripts run by the same Python can read it without asking. **Disconnect** removes it

Still stuck? Open an issue with what you did, what you saw, and the output of `sitetailor doctor`.
