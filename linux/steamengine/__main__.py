"""python3 -m steamengine <command>: the agent, its jobs and the setup."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="steamengine", description="Steam Engine on Linux: the PC side of the Home Assistant integration.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("agent", help="run the agent (started by the systemd user service)")
    sub.add_parser("report", help="send the library, the depots and the update history")
    p_install = sub.add_parser("install", help="install or update games (started by the agent)")
    p_install.add_argument("--app-ids", required=True, help="<appid>[@<drive>],... (drive: where it is mounted, like 440@/mnt/games; not a path with a comma in it)")
    p_install.add_argument("--job-id", default="", help="the job ID Home Assistant gave the job")
    p_uninstall = sub.add_parser("uninstall", help="uninstall a game (started by the agent)")
    p_uninstall.add_argument("--app-id", required=True)
    p_move = sub.add_parser("move", help="move a game to another drive (started by the agent)")
    p_move.add_argument("--app-id", default="")
    p_move.add_argument("--drive", default="", help="the target drive: where it is mounted, like /mnt/games")
    p_move.add_argument("--recover", action="store_true", help="only finish or take back a move that was cut off")
    p_setup = sub.add_parser("setup", help="set up this PC: MQTT broker and login, the systemd service")
    p_setup.add_argument("--mqtt-host", help="address of the MQTT broker")
    p_setup.add_argument("--mqtt-port", type=int, help="port of the MQTT broker (1883)")
    p_setup.add_argument("--mqtt-login", action="store_true", help="ask for the MQTT login again")
    p_setup.add_argument("--pc-name", help="name of this PC, only for a second PC on the same Home Assistant")
    p_setup.add_argument("--no-service", action="store_true", help="do not create or start the systemd user service")
    sub.add_parser("status", help="show what the agent would report, without sending anything")
    sub.add_parser("remove", help="stop the agent and clear its entities in Home Assistant")
    args = parser.parse_args(argv)

    if args.command == "agent":
        from . import agent

        return agent.main()
    if args.command == "report":
        from . import report

        return report.main()
    if args.command == "install":
        from . import install

        return install.main(args.app_ids, args.job_id)
    if args.command == "uninstall":
        from . import uninstall

        return uninstall.main(args.app_id)
    if args.command == "move":
        from . import move

        return move.main(args.app_id, args.drive, args.recover)
    from . import setup_pc

    if args.command == "setup":
        return setup_pc.setup(args)
    if args.command == "status":
        return setup_pc.status()
    return setup_pc.remove()


if __name__ == "__main__":
    sys.exit(main())
