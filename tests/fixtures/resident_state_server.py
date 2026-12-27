#!/usr/bin/env python3
"""A resident anonymous buffer; its bytes and process survive VM checkpoints."""
import hashlib
import json
import socket
import sys

PAGE = 4096
pages = int(sys.argv[2])
data = bytearray(pages * PAGE)
for index in range(pages):
    data[index * PAGE:(index + 1) * PAGE] = bytes([index % 251]) * PAGE
version = 0
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sys.argv[1])
server.listen(4)
while True:
    connection, _ = server.accept()
    with connection, connection.makefile("rwb") as stream:
        request = json.loads(stream.readline())
        if request["action"] == "write":
            index, value = request["page"], request["value"]
            if not 0 <= index < pages or not 0 <= value < 256:
                raise ValueError("out-of-range page/value")
            data[index * PAGE:(index + 1) * PAGE] = bytes([value]) * PAGE
            version += 1
        elif request["action"] != "status":
            raise ValueError("unknown action")
        response = {"sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data), "version": version}
        stream.write((json.dumps(response) + "\n").encode())
        stream.flush()
