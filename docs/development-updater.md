# MyCouchDev updater

The Windows development updater targets the development branch only. Production releases remain manual.

## Safety requirements

- Never modify start.ps1 or Start-MyCouch.ps1 through the updater.
- Preserve local databases, secrets, virtual environments, configuration and Plex snapshots.
- Reject dirty working trees and non-fast-forward updates.
- Run without elevation and require explicit administrator approval for installation.
- Keep the restart and recovery worker independent of the web application.

The current preflight script checks for updates without installing them. Installation and recovery are not yet implemented.
