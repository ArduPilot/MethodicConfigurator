# Install instructions

This software is available for multiple operating systems:

- [Microsoft Windows](#ms-windows-installation)
- [Linux](#linux-installation)
- [macOS](#macos-installation)

After installing it you must also:

- [Install the latest Mission Planner version](#install-mission-planner-software-on-a-pc-or-mac)
- [Install the latest ArduPilot firmware on your flight controller board](#install-ardupilot-firmware-on-the-flight-controller)

## Prerequisites and System Requirements

### Hardware Requirements

- **Flight Controller**: Any ArduPilot-compatible flight controller
- **USB Cable**: For connecting flight controller to PC (data cable, not just power)
- **PC Requirements**:
  - Windows 10/11, Linux, or macOS
  - Minimum 2GB RAM
  - 100MB free disk space
  - USB port

### Software Prerequisites

- **No additional software needed** - ArduPilot Methodic Configurator is self-contained
- **Optional**: Text editor (Notepad++, VS Code) for manual parameter file editing

## MS Windows Installation

The MS Windows Installation file is at the bottom of
[github's AMC project latest release page](https://github.com/ArduPilot/MethodicConfigurator/releases/latest), in the *Assets* section.
You do not need a github account to download this file.

Download the latest
[ardupilot_methodic_configurator_x.x.x_windows_setup.exe](https://github.com/ArduPilot/MethodicConfigurator/releases/latest) installer file.
If the release includes `provenance.sigstore.json`, download it from the same release and follow
[Verify an installer](#verify-an-installer) before running the installer.

If you have an anti-virus program running, it may prompt you to allow the download and installation.
Please tell it to allow the download and installation.
Github also runs [ClamAV to scan the AMC software for virus](https://github.com/ArduPilot/MethodicConfigurator/actions/workflows/gitavscan.yml).

Execute the downloaded file and do the steps highlighted in red.

![AMC install 01](images/AMC_install_01.png)

It is available in multiple languages, select the one that better suits you.

![AMC install 01b](images/AMC_install_01b.png)

Accept the software license.

![AMC install 02](images/AMC_install_02.png)

Create a desktop icon, so that the language setting will take effect.
Most users do not use the command line and do not need to add the application to their path.

![AMC install 03](images/AMC_install_03.png)

Click `Install`.

![AMC install 04](images/AMC_install_04.png)

Click `Finish`.

![AMC install 05](images/AMC_install_05.png)

To run it, double-click on the newly created desktop item.

## Linux Installation

### Older Linux distributions without venv

Install [python pip](https://pypi.org/project/pip/). Then execute the command line:

```bash
sudo apt install python3-tk
pip install -U ardupilot_methodic_configurator
```

To run it, execute the command line:

```bash
ardupilot_methodic_configurator
```

### Newer Linux distributions with venv

You need to create and activate a new virtual environment before you can run the software.

```bash
sudo apt install python3-tk
python -m venv .ardupilot_methodic_configurator_venv
source .ardupilot_methodic_configurator_venv/bin/activate
python -m pip install uv
uv pip install ardupilot_methodic_configurator
```

To run it, execute the command line:

```bash
source .ardupilot_methodic_configurator_venv/bin/activate
ardupilot_methodic_configurator
```

## macOS Installation

The macOS Installation file is at the bottom of
[github's AMC project latest release page](https://github.com/ArduPilot/MethodicConfigurator/releases/latest), in the *Assets* section.
You do not need a github account to download this file.

Download the latest
[ardupilot_methodic_configurator_x.x.x_macos_setup.dmg](https://github.com/ArduPilot/MethodicConfigurator/releases/latest) installer file.
If the release includes `provenance.sigstore.json`, download it from the same release and follow
[Verify an installer](#verify-an-installer) before opening the disk image.

Then install it as follows:

1. In Finder, locate the downloaded `ardupilot_methodic_configurator_x.x.x_macos_setup.dmg` file (usually in your **Downloads** folder).
2. Double‑click the `.dmg` file to open it.
3. In the window that appears, drag **ArduPilot Methodic Configurator** into your **Applications** folder.
4. Eject the mounted installer volume.
From then on you can launch **ArduPilot Methodic Configurator** from **Applications** (or via Spotlight).

Alternatively, follow the Linux installation instructions above.

You might need to also do:

```bash
brew install uv python-tk
```

## Install *Mission Planner* software on a PC or Mac

1. Download and install [Mission Planner](https://firmware.ardupilot.org/Tools/MissionPlanner/).
1. Make sure to install all the recommended device drivers when asked to.

## Install *ArduPilot* firmware on the flight controller

1. Connect the flight controller to the computer using a USB cable.
1. Open *Mission Planner* software.
1. Go to *SETUP* > *Install Firmware* select your vehicle type and install version 4.3.8 **or newer** of the ArduPilot firmware onto the flight controller.
![Install ArduPilot firmware](images/MissionPlanne_install_firmware.png)
1. Wait until the firmware download is complete.
1. Disconnect the USB cable from the flight controller.

## Install command line completion

### Global python argcomplete

For command line (tab) completion for all python scripts that support [argcomplete](https://github.com/kislyuk/argcomplete) do:

```bash
activate-global-python-argcomplete
```

### Fine granular python argcomplete

For Bash (Linux, macOS) autocompletion, add this to your `~/.bashrc`:

```bash
eval "$(register-python-argcomplete ardupilot_methodic_configurator)"
eval "$(register-python-argcomplete extract_param_defaults)"
eval "$(register-python-argcomplete annotate_params)"
eval "$(register-python-argcomplete param_pid_adjustment_update)"
eval "$(register-python-argcomplete mavftp)"
```

For Zsh (Linux, macOS) autocompletion, add these lines to your `~/.zshrc`:

```zsh
autoload -U bashcompinit
bashcompinit
eval "$(register-python-argcomplete ardupilot_methodic_configurator)"
eval "$(register-python-argcomplete extract_param_defaults)"
eval "$(register-python-argcomplete annotate_params)"
eval "$(register-python-argcomplete param_pid_adjustment_update)"
eval "$(register-python-argcomplete mavftp)"
```

The Windows per-user installer can enable PowerShell tab completion by updating the current user's
PowerShell profiles. This task is unchecked by default. Select it only if PowerShell allows local
scripts: with the default Windows PowerShell Restricted execution policy, a profile causes a script
execution error at startup. PowerShell must also start with profiles enabled for completion to load.
Open a new PowerShell session after installing. Select the PATH task too if you want to run the
commands by name. The task affects the installing user; for all-users installs or manual setup, add
the module to each user's profile as described below.

For manual PowerShell (MS Windows) autocompletion, run this command in PowerShell:

```powershell
notepad $PROFILE
```

For the default per-user installation, add this line to the file:

```powershell
Import-Module "$env:LOCALAPPDATA\Programs\ardupilot_methodic_configurator\ardupilot_methodic_configurator_command_line_completion.psm1"
```

For an all-users installation on 64-bit Windows, use:

```powershell
Import-Module "${env:ProgramFiles(x86)}\ardupilot_methodic_configurator\ardupilot_methodic_configurator_command_line_completion.psm1"
```

If you selected a different installation directory, use the module path in that directory instead.

## Verify installer security and integrity

GitHub releases that include `provenance.sigstore.json` provide signed build provenance for the Windows installer,
macOS disk image, Linux AppImage, source archive, dependency lockfile, and source SBOM. The signature binds each
file's SHA-256 digest to the GitHub Actions workflow and source commit.

### Verify an installer

Download the installer and `provenance.sigstore.json` from the same
[GitHub release](https://github.com/ArduPilot/MethodicConfigurator/releases). Use [GitHub CLI](https://cli.github.com/)
2.102.0 or later and run the verification command in the download directory. Replace `INSTALLER_FILENAME` with the
downloaded filename. For a stable release, replace `vX.Y.Z` with the release tag.

```text
gh attestation verify "INSTALLER_FILENAME" --bundle provenance.sigstore.json --repo ArduPilot/MethodicConfigurator --signer-workflow ArduPilot/MethodicConfigurator/.github/workflows/package_and_release.yml --source-ref refs/tags/vX.Y.Z --deny-self-hosted-runners
```

For the rolling development build, replace `COMMIT_SHA` with the full commit SHA under **Build Info** in the release notes.
If the notes omit it, open the commit linked by the `latest-development-build` tag to get its full SHA.

```text
gh attestation verify "INSTALLER_FILENAME" --bundle provenance.sigstore.json --repo ArduPilot/MethodicConfigurator --signer-workflow ArduPilot/MethodicConfigurator/.github/workflows/package_and_release.yml --source-ref refs/heads/master --source-digest COMMIT_SHA --deny-self-hosted-runners
```

Run the installer only after verification succeeds. If verification fails, download both files again from the official
release page and rerun the verification command on the new downloads.

### Verify the source SBOM

Use the installer verification command with the downloaded `*-sbom.spdx.json` filename to verify the standalone SBOM file.
To verify the signed association between the SPDX 3 SBOM and its source archive, download `source-sbom.sigstore.json` from
the same release and run the following command with the archive filename. You can also use the published dependency lockfile
as the subject. Add `--format json` to inspect the signed SPDX document.

```text
gh attestation verify "SOURCE_ARCHIVE_FILENAME" --bundle source-sbom.sigstore.json --repo ArduPilot/MethodicConfigurator --signer-workflow ArduPilot/MethodicConfigurator/.github/workflows/package_and_release.yml --source-ref refs/tags/vX.Y.Z --deny-self-hosted-runners --predicate-type https://spdx.dev/Document/v3
```

For a development build, use `--source-ref refs/heads/master --source-digest COMMIT_SHA` in the archive verification command,
with the same commit SHA used for installer verification.

The SBOM describes the source archive and universal dependency resolution. The component set shipped in each installer
depends on its platform and build.

<!-- Gurubase Widget -->
<script async src="https://widget.gurubase.io/widget.latest.min.js"
    data-widget-id="uE4kxEE4LY3ZSyfNsF5bU6gIOnWGTBOL_e16KwDH-0g"
    data-text="Ask AI"
    data-margins='{"bottom": "1rem", "right": "1rem"}'
    data-light-mode="true"
    id="guru-widget-id">
</script>
