"""Prepare Nexus settings once without printing secrets, overwriting .env or installing software."""
import argparse
import os
from pathlib import Path
import secrets

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8080,help="Local host port; defaults to 8080")
    args=parser.parse_args()
    if not 1024<=args.port<=65535:
        parser.error("Choose an unprivileged port between 1024 and 65535")
    path=Path(__file__).resolve().parent.parent/".env"
    try: fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    except FileExistsError:
        print("Existing .env wasn't changed. Keep its owner token to preserve the OAuth vault.")
        return
    with os.fdopen(fd,"w",encoding="utf-8") as out:
        out.write("NEXUS_BIND=127.0.0.1\n")
        out.write(f"NEXUS_PORT={args.port}\n")
        out.write(f"NEXUS_OWNER_TOKEN={secrets.token_hex(32)}\n")
        out.write(f"NEXUS_WORKER_TOKEN={secrets.token_hex(32)}\n")
    print(f"Created private .env. Open http://127.0.0.1:{args.port} after docker compose up --build -d.")

if __name__=="__main__":
    main()
