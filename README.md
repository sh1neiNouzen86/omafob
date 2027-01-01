# OmaFob

Two-factor codes in the [Omarchy](https://omarchy.org/) bar. Import every
account from Google Authenticator in one scan.

![The OmaFob panel](preview.png)

Not a login guard for Omarchy. It replaces the authenticator app on your
phone. Omarchy only.

Keybind, type `gh`, Enter. The code is on your clipboard, wiped 30 seconds
later.

## Why

When I am doing research work I keep my phone out of the room. It sits in the
bedroom, and every code meant getting up to fetch it. So I built this.

## Install

```bash
omarchy plugin add https://github.com/yogeshojha/omafob.git --enable
```

```bash
sudo pacman -S --needed gnupg wl-clipboard zbar grim slurp qt6-multimedia zxing-cpp
```

Fingerprint unlock also uses `fprintd`, which Omarchy installs when you enroll a
finger.

The widget requires Qt Multimedia to load. Its camera scanner uses the
`ZXingReader` executable from `zxing-cpp` (tested with version 3.1.1);
screen capture and the command-line camera scanner use ZBar.

Keybind, in `~/.config/hypr/bindings.conf`:

```
bindd = SUPER SHIFT, O, OmaFob, exec, omarchy-shell yogeshojha.omafob toggle
```

## Import

Google Authenticator: `⋮` → Transfer accounts → Export accounts. One QR holds
every account you pick.

- **Camera**: `Ctrl+W`, hold the phone up to the webcam.
- **Screen**: `Ctrl+I`, choose **Scan the screen**, and drag a box over the QR.
- **Paste**: an `otpauth://` link, or a path to a QR image.

Re-importing the same export is safe. Accounts already stored are skipped.

## Keys

| Key | |
|---|---|
| any letter | filter the list |
| `Enter` | copy the selected code |
| `↑` `↓` | move |
| `Backspace` / `Ctrl+U` | edit or clear the filter |
| `Del` | remove an account |
| `Ctrl+I` | open import options |
| `Ctrl+W` | scan from the camera |
| `Ctrl+S` | settings |
| `Ctrl+L` | lock |
| `Enter` while locked | scan for your finger again |
| any letter while locked | type the passphrase instead |
| `Esc` | clear the filter, then close |

Letters go to the filter.

## Settings

`Ctrl+S`, or `Setup > Plugins`.

| | |
|---|---|
| Privacy mode | codes stay masked in the panel, default off |
| Countdown ring | ring around the bar icon, default off |
| Clear clipboard after | default 30 seconds |
| Auto-lock vault | default off |
| Fingerprint unlock | default always |
| Group digits | `418 293` instead of `418293` |

Privacy mode shows every account as `••• •••` and never reveals a code. `Enter`
still copies. For screen sharing and open offices.

![Privacy mode](screenshots/privacy.png)

## Fingerprint

With a reader that `fprintd` supports and an enrolled finger, touch the reader
instead of typing the passphrase. Enroll in `Setup > Security > Fingerprint`.
Any enrolled finger works. The panel asks for your finger first. Start typing,
or click `Use passphrase`, to bring up the passphrase field. Without a reader,
or with the lid closed, nothing changes.

| | |
|---|---|
| Always | type the passphrase once, then only your finger, after a restart too. The default |
| After first unlock | type the passphrase after every login, then your finger works |
| Off | only the passphrase opens the vault |

A vault made before you enrolled a finger asks for its passphrase one last time.
Typing it always works. Five misses in a row turn the finger off until you do.
The reader is released when the panel closes, when the screen locks, and after a
minute.

With `Always`, the command line asks for your finger as well. Press `Ctrl+C` to
type the passphrase. `omafob passwd` always asks for it.

## Security

- Vault: `gpg --symmetric`, AES-256, SHA-512, at
  `~/.local/share/omafob/vault.gpg`, mode `0600` in a `0700` directory.
- The passphrase reaches gpg on its own fd, never `argv`. `--no-symkey-cache`.
- The helper holds the secrets. The shell receives codes and expiry times.
- Copies use `wl-copy --sensitive`. Codes stay out of clipboard history.
- Screen capture is piped to ZBar. For the embedded camera preview, Qt writes
  short-lived frames to a private memory-backed `/dev/shm` directory for
  ZXing-C++ to decode. Frames and the directory are removed after scanning.
  The command-line camera scan uses ZBar.
- A fingerprint is a yes or no from `fprintd`. It holds no key, so fingerprint
  unlock has to keep the passphrase somewhere:
  - `After first unlock`: in the helper's memory while the vault is locked. Other
    programs cannot read that memory (`PR_SET_DUMPABLE`). Never on disk.
  - `Always`: in `vault.gpg.sealed`, encrypted by `systemd-creds --user` to your
    account on this machine. It is useless on another machine, but any
    program running as you can open it, locked vault or not. Without a TPM, so
    can someone holding an unencrypted disk. Needs systemd 256 or later.
  - Any other setting deletes `vault.gpg.sealed`, and so do five misses.
- Children carry `PR_SET_PDEATHSIG`. A killed helper releases the camera.
- Deleting an account deletes `vault.gpg.previous` with it.

Plugins run unsandboxed inside `omarchy-shell`, and the helper runs as you.
While the vault is unlocked, anything running as your user can ask it for
codes. The encryption covers the vault at rest.

## HOTP

Counter-based accounts import and show a `COUNTER` tag. Codes for them are not
generated yet.

## Command line

```bash
ln -s ~/.config/omarchy/plugins/yogeshojha.omafob/omafob ~/.local/bin/omafob
```

```bash
omafob status                   # where the vault is
omafob list                     # stored accounts
omafob code github              # one code
omafob scan                     # import from the screen
omafob camera                   # import from the webcam
omafob add <link-or-image>      # import a link or QR image
omafob remove github            # delete an account
omafob passwd                   # change the passphrase
```

`--vault <path>` for a vault elsewhere.

## Development

```bash
python3 test/test_twofa.py
python3 test/test_security.py
python3 test/test_fingerprint.py
ruff check .
qmllint -I /usr/share/omarchy/shell *.qml
omarchy plugin validate .
```

`Panel.qml` holds the views and the keyboard model, `BarSlot.qml` the bar item,
`AccountRow.qml` a row, `VaultController.qml` the helper process and the
countdown, `Model.js` the pure helpers, `twofa/` the helper.

The helper speaks line-delimited JSON on stdin. Each request carries a `seq`
that comes back on the reply. Account ids go in `id`.

Saving under `~/.config/omarchy/plugins/` reloads the shell and re-locks the
vault. A QML compile error is cached; run `omarchy-restart-shell` after fixing
one.

## Remove

```bash
omarchy plugin remove yogeshojha.omafob
```

The vault stays. `rm -rf ~/.local/share/omafob` removes it too.

MIT
