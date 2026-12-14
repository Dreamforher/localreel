"""Dedicated disposable server used to interrupt a real cross-volume operation."""
import os
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backend import moves
from run import main


def stop_at(stage):
    if stage==os.environ["TEST_STOP_STAGE"]:
        os._exit(71)


if __name__=="__main__":
    moves.checkpoint=stop_at
    main()
