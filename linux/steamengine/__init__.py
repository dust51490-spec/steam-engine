"""Steam Engine on Linux: the PC side of the Home Assistant integration.

The same job as the PowerShell scripts in windows/ do on Windows, speaking the same MQTT protocol
(PROTOCOL.md): an agent that reports the Steam client and the PC and takes commands, the library
report, and the install and uninstall jobs. Started as ``python3 -m steamengine <command>``.
"""

__version__ = "0.1.0"
