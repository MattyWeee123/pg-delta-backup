"""A byte stream from one VM to the other over a TCP port the bench already uses (pgdelta's 7000), for files the
page classifier needs on the destination. Standard library only.

    python3 pipe.py recv PORT > stream        (the destination; one connection, then exits)
    python3 pipe.py send HOST PORT < stream   (the source)
"""
import shutil
import socket
import sys

BUF = 4 << 20


def main(argv):
    if argv[:1] == ['recv'] and len(argv) == 2:
        with socket.create_server(('', int(argv[1]))) as server:
            conn, _ = server.accept()
            with conn, conn.makefile('rb') as stream:
                shutil.copyfileobj(stream, sys.stdout.buffer, BUF)
        return 0
    if argv[:1] == ['send'] and len(argv) == 3:
        with socket.create_connection((argv[1], int(argv[2])), timeout=60) as conn:
            conn.settimeout(None)
            while True:
                chunk = sys.stdin.buffer.read(BUF)
                if not chunk:
                    break
                conn.sendall(chunk)
            conn.shutdown(socket.SHUT_WR)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
