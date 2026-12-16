"""Windows entry point for the stdio server and its WindowMaker child process."""
import sys


def main():
    # In a frozen build sys.executable is this executable. Only dispatch the
    # specific child module used by native.launch_driver, including UAC launches.
    if len(sys.argv) == 4 and sys.argv[1:3] == ['-m', 'intouch_mcp.uidriver']:
        from intouch_mcp.uidriver import main as run_driver
        return run_driver(sys.argv[3])

    from intouch_mcp.server import main as run_server
    return run_server()


if __name__ == '__main__':
    sys.exit(main())
