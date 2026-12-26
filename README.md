# freezeshot

A fast screenshot tool for [Hyprland](https://hypr.land). Press a key, the screen freezes, drag an area or click a
window. It is copied, and saved where you like, the moment you let go.

| Do this | To get |
|---|---|
| Drag | That area |
| Click | The window under the mouse |
| `Space` | The whole monitor |
| Hold `Shift` while doing any of these | Draw on it first |
| `Esc` or right click | Cancel |

Changed your mind? Click the "Copied" popup to draw on the screenshot you just took.

**Drawing:** pen `P`, arrow `A`, box `B`, hide `H`, colours `1`-`5`, undo `Ctrl+Z`, finish `Enter`.
Hide covers things with big blocks. Don't rely on it for passwords; leave those out of the picture.

## Install

```sh
git clone <this repository>
cd freezeshot
./install.sh
```

On Arch it offers to install what is missing. On other distributions, install these first: Python 3 with PyGObject,
GTK 4.14 or newer, gtk4-layer-shell, grim, wl-clipboard and libnotify.

Then add a keybind to your Hyprland config, and turn off the layer animation so it appears instantly.

`hyprland.conf`:

```ini
bind = ALT, S, exec, ~/.local/bin/freezeshot
layerrule = no_anim on, match:namespace ^freezeshot$
exec-once = ~/.local/share/freezeshot/freezeshot.py --gapplication-service
```

`hyprland.lua`:

```lua
hl.bind("ALT + S", hl.dsp.exec_cmd("~/.local/bin/freezeshot"))
hl.layer_rule({ match = { namespace = "^freezeshot$" }, no_anim = true })
hl.on("hyprland.start", function()
    hl.exec_cmd("~/.local/share/freezeshot/freezeshot.py --gapplication-service")
end)
```

The last part is optional. It loads the tool at login, so the first screenshot is as quick as the rest.
Layer rule syntax has changed between Hyprland versions; if yours complains, check the
[wiki](https://wiki.hypr.land/Configuring/Basics/Window-Rules/).

Clicking the popup needs a notification daemon with actions, such as dunst, mako or swaync.

## Settings

The first time you use it, freezeshot asks where to save: your screenshots folder, a folder you pick, or nowhere (only
copy). Run `freezeshot settings` to change that later.

The colours are in `~/.config/freezeshot/config.ini`; see `config.example.ini`.

## Update and remove

```sh
git pull && ./install.sh
./install.sh uninstall
```
