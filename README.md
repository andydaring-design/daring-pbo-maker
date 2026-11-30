# dzpbo

A PBO tool for DayZ modding on Linux, standing in for Addon Builder. It's a single Python file with no extra packages needed.

## Install (Linux Mint)

```bash
mkdir -p ~/.local/bin
cp dzpbo.py ~/.local/bin/dzpbo
chmod +x ~/.local/bin/dzpbo
sudo apt install python3-tk      # only needed for the window
```

## Window

```bash
dzpbo gui
```

Set the source folder, output folder and project root (your `DayZWork` folder, which acts as the P: drive), then press **Pack**. Settings are saved in `~/.config/dzpbo.json`.

## Command line

```bash
dzpbo pack  /media/andy/Eden/DayZWork/Daring_ShatteredMoon -o ~/mods/@ShatteredMoon/addons -r /media/andy/Eden/DayZWork -k ~/keys/DaringMods.biprivatekey
dzpbo keygen DaringMods -o ~/keys
dzpbo sign   file.pbo ~/keys/DaringMods.biprivatekey
dzpbo verify file.pbo ~/keys/DaringMods.bikey
dzpbo list   file.pbo
dzpbo unpack file.pbo -o folder
dzpbo derap  config.bin            # print it as text
dzpbo rapify config.cpp -r /media/andy/Eden/DayZWork
```

## What `pack` does

- **Prefix:** taken from `$PBOPREFIX$` in the folder, or the folder name. Override it with `-p`.
- **Exclusions:** skips `.blend`, `.psd`, `.git` and similar by default. `--also-exclude` adds patterns; `-x` replaces the defaults.
- **Configs:** binarizes `config.cpp` to `config.bin` with `#include`, `#define`, macro and `#ifdef` support. If a config can't be binarized, it's packed as text and the log says why. `--rapify rvmat,bisurf` binarizes extra file types too.
- **Signing:** with `-k`, signs the PBO using v3 signatures, writing `<file>.pbo.<key>.bisign`.
- **Models:** `.p3d` files are packed unchanged, because model binarizing needs Bohemia's Windows-only `binarize.exe`.

Keep the `.biprivatekey` private. Servers need the `.bikey` in their `keys` folder.
