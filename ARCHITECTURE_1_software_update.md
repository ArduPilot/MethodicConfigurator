# Software Update Sub-Application Architecture

## Overview

The Software Update sub-application is responsible for checking if there is a newer software version available,
downloading and updating the ArduPilot Methodic Configurator to the latest version.
This ensures users always have access to the latest features, bug fixes, and security updates.

## Requirements Analysis

### Functional Requirements

1. **Version Check**
   - ✅ Checks current version against latest via GitHub releases API
   - ✅ Handles network connectivity issues with proper exception handling
   - ✅ Validates version format using `packaging.version.parse()`
   - ✅ Supports semantic versioning and prerelease versions

2. **Update Detection**
   - ✅ Detects newer versions using semantic version comparison
   - ✅ Distinguishes between version types (major/minor/patch/prerelease)
   - ✅ Uses stable release channel by default (filters pre-releases)
   - ✅ Provides change information from GitHub release body

3. **Download Management**
   - ✅ Downloads from verified GitHub sources with SSL verification
   - ✅ SHA256 checksum validation for downloaded files (when available in release)
   - ✅ Resume capability for interrupted downloads with Range headers
   - ✅ Retry logic with exponential backoff and jitter (3 retries by default)
   - ✅ Provides download progress feedback via callback

4. **Installation Process**
   - ✅ Windows: Creates batch file to run installer after app exit with integrity validation
   - ✅ macOS: Downloads `.dmg`, mounts it with `hdiutil`, copies `.app` to `/Applications` with `ditto`, then unmounts
   - ✅ Linux: Uses pip/uv to install updated package from PyPI
   - ✅ File integrity validation (size, magic bytes, SHA256 when available)
   - ✅ Automatic cleanup of invalid/corrupted downloads

5. **User Interface**
   - ✅ Clear update information display with scrollable content
   - ✅ User choice to update or skip with proper button handling
   - ✅ Download and installation progress display
   - ✅ Graceful handling of user cancellation

6. **Error Handling**
   - ✅ Network failures handled with automatic retry (3 attempts with exponential backoff)
   - ✅ Recovery from corrupted downloads via integrity checks and cleanup
   - ✅ Clear error messages with logging at appropriate levels (error/debug)
   - ✅ Graceful handling of partial downloads with resume support

### Non-Functional Requirements

1. **Security**
   - ✅ Downloads from verified GitHub HTTPS sources
   - ✅ SSL certificate validation enabled (`verify=True`)
   - ✅ SHA256 checksum verification of downloaded files (when available in GitHub releases)
   - ✅ File magic byte validation (PE header for Windows, ZIP for wheels)
   - ✅ File permission restrictions (chmod 0o600) where supported
   - ✅ Proper certificate and SSL/TLS handling

2. **Performance**
   - ✅ Version checking completes quickly (GitHub API is fast)
   - ✅ Downloads use efficient streaming with configurable block size (8KB default)
   - ✅ Resume capability avoids re-downloading completed portions
   - ✅ Non-blocking UI during downloads and installation

3. **Reliability**
   - ✅ Graceful handling of interrupted operations with proper exception handling
   - ✅ System stability maintained during updates (uses separate processes)

4. **Usability**
   - ✅ Intuitive update process requiring minimal user intervention
   - ✅ Clear and accurate progress feedback with percentage and status messages
   - ✅ Actionable and user-friendly error messages

Legend:
 ✅ **IMPLEMENTED**
 ⚠️ **PARTIALLY IMPLEMENTED**

## Architecture

### Components

#### Core Module

- **File**: `data_model_software_updates.py`
- **Purpose**: Contains the business logic for version checking, downloading, and installation orchestration
- **Key Types and Functions**:
  - `UpdateOffer`: Frozen dataclass holding the `release` and the formatted `version_info` of an update worth offering
  - `assess_release(release, current_version)`: Pure decision with no I/O and no logging
    - Returns an `UpdateOffer`, or `None` when `current >= latest`
    - Raises `KeyError` (no `tag_name`) or `ValueError` (unparsable version)
  - `offer_update(release, current_version, presenter)`: Orchestrates one offer: assess, open the releases page, ask the presenter, install on consent
    - Receives an injected `UpdatePresenter` callable instead of importing the GUI
  - `install_release(release, progress_callback)`: Runs the `InstallPlan` chosen by `select_install_plan()` and handles installation errors
  - `UpdatePresenter`: Type alias for `presenter(version_info, download) -> bool`, where `download(progress_callback) -> bool` runs the download and installation
  - `format_version_info()`: Cleans and formats release notes for display
  - `add_update_argparse_arguments(parser)`: Adds the `--skip-check-for-updates` argument
  - `check_for_software_updates(presenter)`: Main entry point function, called with the presenter by `__main__.py`
- **Actual Dependencies**:
  - `packaging.version` for semantic version comparison ✅
  - `httpx2` for HTTP operations (via backend_internet) ✅
  - `webbrowser` for opening the GitHub releases page before the user is asked for consent ✅
  - `platform` for OS-specific installation logic ✅
  - `re` for release notes formatting ✅

#### User Interface

- **File**: `frontend_tkinter_software_update.py`
- **Purpose**: Provides the GUI dialog for user interaction during update process
- **Key Classes and Functions**:
  - `UpdateDialog`: Main dialog window with version info and progress display
  - `present_update_dialog()`: Tkinter presenter that shows `UpdateDialog` and returns the user's decision. `__main__.py` injects it into the core module
- **Actual Dependencies**:
  - `tkinter` and `tkinter.ttk` for GUI components ✅
  - `ScrollFrame` for scrollable release notes display ✅
  - `BaseWindow` for consistent window behavior ✅

#### Backend Internet Module

- **File**: `backend_internet.py`
- **Purpose**: Handles the GitHub API, the generic file download, and the platform installers
- **Key Functions**:
  - `get_release_info()`: GitHub API communication with rate limit handling
  - `download_file_from_url()`: File download with retry, resume, and progress tracking
  - `download_and_install_on_windows(asset, release, progress_callback)`: Windows `.exe` installer: obtains the verified asset, then launches it via a batch file
  - `download_and_install_on_macos(asset, release, progress_callback)`: macOS `.dmg` installer: obtains the verified asset, then mounts, copies `.app`, and unmounts
  - `download_and_install_pip_release()`: Linux pip/uv installation from PyPI, returns `bool`

- **Actual Dependencies**:
  - `httpx2` with SSL verification and proxy support ✅
  - `subprocess` for Windows batch file execution and pip operations ✅
  - `tempfile` for secure temporary directories ✅
  - `random` for retry backoff jitter ✅
  - `contextlib` for exception suppression ✅
  - `os` for system operations ✅

#### Backend Release Assets Module

- **File**: `backend_release_assets.py`
- **Purpose**: Owns the trust policy for update downloads: the one place that decides whether a release file may be installed
- **Public Interface**:
  - `download_verified_asset(release, asset, dest_path, download, progress_callback, magic_bytes, magic_error_msg)`:
    returns `True` only for a file that passed all applicable checks below
    - Otherwise returns `False`, logs the reason and deletes invalid files
    - Raises `KeyError` if the asset has no `name` or `browser_download_url`
    1. GitHub HTTPS URL whitelist, checked before any network access
    2. Expected SHA256 discovery from the release (`get_expected_sha256_from_release()`: the asset `digest` field, else a checksum asset)
    3. Download through the injected `Downloader`, which keeps this module free of the generic download engine (and of a circular import with `backend_internet`)
    4. SHA256 verification fails open with a warning when no digest can be obtained,
       including when a published checksum file cannot be fetched
    5. File size and optional magic bytes validation
  - Progress is 0.0-100.0 and stays at 100% after the download completes
- **Actual Dependencies**: `httpx2` (checksum asset download), `hashlib`, `re` for checksum parsing ✅

### Data Flow

1. **Application Startup Check**
   - Main application calls `check_for_software_updates()` during startup
   - Function checks current version from `__version__` and gets git hash
   - Skippable via `--skip-check-for-updates` command line argument

2. **Version Retrieval and Comparison**
   - Calls `get_release_info("/latest", should_be_pre_release=False)` from backend_internet
   - Uses GitHub releases API to get latest stable release information
   - Compares versions using `packaging.version.parse()` for semantic versioning

3. **Update Available Decision**
   - `assess_release()` decides purely: if `current >= latest` it returns `None`, and `offer_update()` logs "Already running latest version" and returns False
   - If an update is available, `offer_update()` opens the GitHub releases page in the browser, **before** asking for consent
     - This is intentional: the user reads the full release notes in the browser to decide whether to upgrade
     - The page opens whatever the answer is, including when the user declines. Do not move it after the consent
   - Then it calls the injected presenter with the version information and a download action. The core module does not import tkinter

4. **User Interaction Phase**
   - `present_update_dialog()` creates `UpdateDialog` with the version information and download action
   - UpdateDialog shows scrollable version information with release notes
   - User can choose to download/install or cancel via dialog buttons
   - Progress bar appears during download/installation process

5. **Download and Installation Phase**
   - `select_install_plan()` decides the installer from the platform and release assets without doing any I/O
     - It returns an `InstallPlan` whose `run(release, progress_callback)` is the same for every platform, so `install_release()` never branches on the platform
     - Windows uses the `.exe` (else the update fails), macOS uses the `.dmg` (else pip), other platforms use pip
   - **Windows**: Obtains the verified `.exe` through `download_verified_asset()` (SHA256, PE header), creates batch file
   - **macOS**: Obtains the verified `.dmg` through `download_verified_asset()`, mounts with `hdiutil`, copies `.app` bundle to `/Applications` using `ditto`, then unmounts
   - **Linux**: Installs via pip/uv from PyPI
   - ✅ Progress callback provides real-time feedback during download
   - ✅ Post-download steps (checksum, file validation, install) keep progress at 100% with a status message, so the progress bar never drops back
   - ✅ SHA256 integrity validation of downloaded files (when checksums available)
   - ✅ File format validation (PE headers for .exe, ZIP headers for .whl)
   - ✅ Automatic cleanup of invalid downloads

6. **Application Exit for Update**
   - Windows: Main application exits (`os._exit(0)`) to allow installer to run
   - macOS: Application continues after DMG installation completes; user must restart manually
   - Linux: Application continues after pip installation completes
   - Update process returns True to signal main application to exit

### Integration Points

- ✅ **Main Application**: Called from `__main__.py` during startup before other sub-applications
- ✅ **Logging System**: Uses standard Python logging for all update activities and errors
- ✅ **File System**:
  - Windows: Uses `tempfile.TemporaryDirectory()` for secure temporary file handling
  - macOS: Uses `tempfile.TemporaryDirectory()`; mounts/unmounts DMG via `hdiutil`; copies `.app` via `ditto`
  - Linux: Manages pip/uv package installation
- ✅ **Internet Backend**: Uses `backend_internet.py` for GitHub API communication and file downloads
- ✅ **Frontend Components**: Uses `BaseWindow` and `ScrollFrame` for consistent UI behavior

### Security Considerations

- ✅ **SSL/TLS Verification**: All downloads use `verify=True` for SSL certificate validation
- ✅ **Verified Sources**: Updates only come from GitHub releases API with HTTPS
- ✅ **File Integrity Verification**: SHA256 checksum validation when available in releases
- ✅ **File Format Validation**: Magic byte checks for executables and archives
- ✅ **Permission Hardening**: Restricts file permissions (chmod 0o600) where supported
- ✅ **Input Validation**: Validates file sizes and formats before execution

### Error Handling Strategy

- ✅ **Network Errors**: Comprehensive handling of `RequestException`, `Timeout`, and connection errors
- ✅ **Retry Logic**: Automatic retry with exponential backoff and jitter (3 attempts by default)
- ✅ **Download Corruption**: SHA256 validation, file size checks, and magic byte verification
- ✅ **Resume Capability**: Partial downloads can be resumed using HTTP Range headers
- ✅ **Installation Failures**: Exception handling with logging for Windows, macOS DMG, and pip installation failures
- ✅ **Permission Errors**: Catches specific exceptions (`OSError`, `PermissionError`, `NotImplementedError`)
- ✅ **User Feedback**: Clear error messages logged at appropriate levels (error/debug)
- ✅ **Resource Cleanup**: Automatic cleanup of invalid/corrupted downloads with error logging

### Testing Strategy

- ✅ **Unit Tests**: Comprehensive unit tests for version comparison, format functions, and core logic
- ✅ **Checksum Testing**: Tests for SHA256 parsing from various release asset formats
- ✅ **Retry Logic Testing**: Tests for exponential backoff and jitter in retry scenarios
- ✅ **Resume Testing**: Tests for partial download resume with Range headers
- ✅ **Integration Tests**: Tests for download and installation workflows with mocking
- ✅ **Mock Testing**: Extensive mocking of network operations and external dependencies
- ✅ **Error Path Testing**: Tests for various error conditions and exception handling
- ✅ **UI Testing**: Frontend dialog tests with proper setup and teardown
- ✅ **Platform Testing**: Tests for Windows, Linux, and macOS specific code paths including DMG mounting/installation helpers
- ✅ **Version Handling**: Tests for prerelease versions, malformed tags, and edge cases
- ⚠️ **Security Testing**: File validation tests (size, magic bytes) but no malicious payload testing
- ✅ **Real Network Testing**: Integration tests with actual GitHub API calls (marked with `@pytest.mark.integration`)

## File Structure

```text
data_model_software_updates.py          # Core update logic and orchestration ✅
frontend_tkinter_software_update.py     # GUI dialog interface ✅
backend_internet.py                     # Download engine and platform installers ✅
backend_release_assets.py               # Verified release asset: URL whitelist, SHA256, file validation ✅
tests/acceptance_software_update.py     # Acceptance tests for the application requirements defined on top of this file ✅
tests/bdd_software_update.py             # BDD tests ✅
tests/integration_software_update_github_api.py  # Integration tests with actual GitHub API calls ✅
tests/unit_backend_internet.py          # Backend download, retry and installer tests ✅
tests/unit_backend_release_assets.py    # Verified release asset tests ✅
tests/unit_backend_release_assets_checksum_parsing.py  # SHA256 checksum parsing tests ✅
tests/unit_backend_internet_download_resume.py   # Unit tests for download_resume logic ✅
tests/unit_data_model_software_updates.py        # Unit tests for core logic ✅
tests/unit_frontend_tkinter_software_update.py   # UI dialog tests ✅
```

**Additional Supporting Files** ✅:

- `backend_filesystem.py` - Used for git hash retrieval
- `frontend_tkinter_base_window.py` - Base window class
- `frontend_tkinter_scroll_frame.py` - Scrollable content widget

## Dependencies

### Actual Implementation Dependencies

**Core Module (`data_model_software_updates.py`)**:

- `packaging.version` for version comparison
- `httpx2` for HTTP operations
- `webbrowser` for opening release URLs
- `platform` for OS detection
- `re` for text processing

**Backend Internet (`backend_internet.py`)**:

- `httpx2` with timeout, SSL verification, and proxy support
- `subprocess` for Windows batch file execution, macOS `hdiutil`/`ditto`, and pip operations
- `tempfile` for secure temporary file handling
- `contextlib` for exception suppression
- `random` for retry backoff jitter
- `os` for system operations and environment variables
- `backend_release_assets` for the verified download of release assets

**Backend Release Assets (`backend_release_assets.py`)**:

- `httpx2` to download checksum assets from a release
- `hashlib` for SHA256 computation
- `re` for checksum parsing from release assets

**Frontend (`frontend_tkinter_software_update.py`)**:

- `tkinter` and `tkinter.ttk` for GUI components
- Custom `ScrollFrame` for scrollable content
- `BaseWindow` for consistent UI behavior

## Known Limitations

### Security Limitations

1. **PE Validation (Windows)**
   - **Current Implementation**: Only validates DOS header (MZ signature) of Windows executables
   - **Limitation**: Does not perform full PE structure validation (headers, sections, imports)
   - **Rationale**: Full PE validation would require additional dependencies (e.g., `pefile` library)
   - **Mitigation**: SHA256 checksum verification provides primary integrity protection
   - **Risk Assessment**: Low - checksums and GitHub HTTPS provide adequate security for typical use cases

2. **DMG Validation (macOS)**
   - **Current Implementation**: Validates file size and sets permissions only; no DMG magic bytes check
   - **Limitation**: Does not inspect the DMG binary header or quarantine flags
   - **Rationale**: macOS Gatekeeper and SHA256 checksums provide primary integrity protection
   - **Mitigation**: SHA256 checksum verification and GitHub HTTPS downloads
   - **Risk Assessment**: Low - equivalent protection level to the Windows implementation

3. **macOS Restart**
   - **Current Implementation**: User must manually restart the application after macOS DMG installation
   - **Limitation**: Unlike Windows (which auto-restarts via batch file), macOS does not auto-relaunch
   - **Rationale**: Relaunching from within a newly-installed `.app` requires additional complexity
   - **Risk Assessment**: Minor usability gap; user is informed via progress message
