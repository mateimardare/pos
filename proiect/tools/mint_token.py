"""Get a token from the Identity service (Lab 2, gRPC Login) for Postman.

    python -m tools.mint_token <username> <password>
"""
import argparse
import os
import sys

import grpc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import settings  # noqa: E402
from app.proto import idm_pb2, idm_pb2_grpc  # noqa: E402


def login(username: str, password: str) -> str:
    with grpc.insecure_channel(settings.idm_grpc_addr) as channel:
        stub = idm_pb2_grpc.IdentityServiceStub(channel)
        return stub.Login(idm_pb2.LoginRequest(username=username, password=password)).token


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("password")
    a = ap.parse_args()
    print(login(a.username, a.password))
