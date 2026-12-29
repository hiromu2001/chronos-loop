"""python3 -m agent_large {doctor|init|run|status|migrate} の入口。"""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
